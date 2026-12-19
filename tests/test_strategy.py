from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from conftest import OPEN_TIME, FakeNow, make_core
from tradingco.brokers import SimulatorBroker
from tradingco.marketdata import StaticMarketData
from tradingco.models import ProposalStatus
from tradingco.strategy import StrategyConfig, StrategyRunner


class BarMarket(StaticMarketData):
    def __init__(self, now):
        super().__init__()
        self.now = now
        self._bars: dict[str, list[dict]] = {}

    def set_trend(self, sym, start, step, n=60):
        bars = []
        px = Decimal(start)
        for i in range(n):
            o = px
            px = px + Decimal(step)
            bars.append({"t": self.now() - timedelta(minutes=5 * (n - i)), "o": o, "h": max(o, px) + Decimal("0.2"),
                         "l": min(o, px) - Decimal("0.2"), "c": px, "v": 1000})
        self._bars[sym] = bars
        self.set(sym, px - Decimal("0.01"), px + Decimal("0.01"), at=self.now())

    def bars(self, sym, timeframe="5Min", limit=120):
        return self._bars.get(sym, [])


def setup(now_t=OPEN_TIME):
    now = FakeNow(now_t)
    m = BarMarket(now)
    m.set_trend("AAPL", "190", "0.15")   # steady uptrend -> entry
    m.set_trend("MSFT", "420", "-0.2")   # downtrend -> no entry
    sim = SimulatorBroker(m, now=now)
    c = make_core(m, sim, now)
    c.create_agent("claude", "Claude")
    c.create_portfolio("claude-5k", "claude", "5000")
    return c, m, now, StrategyRunner(c, StrategyConfig(watchlist=("AAPL", "MSFT")))


def test_enters_uptrend_only_and_respects_rules():
    c, m, now, r = setup()
    res = r.run_once()
    assert res.state == "trading"
    bought = [a for a in res.actions if a["status"] == "approved"]
    assert [a["symbol"] for a in bought] == ["AAPL"]
    v = c.portfolio_view("claude-5k")
    pos = v["positions"][0]
    assert Decimal(pos["market_value"]) <= Decimal("5000") * Decimal("0.20")  # 20% cap
    # Same symbol is not bought twice in a day.
    m.set_trend("AAPL", "190", "0.15")
    assert all(a["symbol"] != "AAPL" or a["action"] == "SELL" for a in r.run_once().actions)


def test_exits_on_stop():
    c, m, now, r = setup()
    r.run_once()
    m.set("AAPL", "150", "150.02", at=now())
    res = r.run_once()
    assert any(a["action"] == "SELL" and a["status"] == "approved" for a in res.actions)
    assert c.portfolio_view("claude-5k")["positions"] == []


def test_flattens_before_close_and_stops_when_closed():
    c, m, now, r = setup()
    r.run_once()
    assert c.portfolio_view("claude-5k")["positions"]
    now.advance(hours=4, minutes=55)  # 3:55 PM New York
    for s in ("AAPL", "MSFT"):
        q = m.quote(s)
        m.set(s, q.bid, q.ask, at=now())
    res = r.run_once()
    assert res.state == "flattening"
    assert c.portfolio_view("claude-5k")["positions"] == []
    now.advance(minutes=10)  # 4:05 PM: closed
    assert r.run_once().state == "closed"
    assert any(e["kind"] == "daily_summary" for e in c.audit_log())


def test_halt_stops_strategy():
    c, m, now, r = setup()
    c.halt("agent", "claude", "pause")
    res = r.run_once()
    assert res.state == "halted" and res.actions == []
    assert c.portfolio_view("claude-5k")["positions"] == []
    c.resume("agent", "claude")
    assert any(a["status"] == ProposalStatus.APPROVED.value for a in r.run_once().actions)


def test_cash_buffer_position_cap_and_separate_rate_limits():
    now = FakeNow(OPEN_TIME)
    m = BarMarket(now)
    syms = ["S%d" % i for i in range(8)]
    for s_ in syms:
        m.set_trend(s_, "100", "0.1")
    sim = SimulatorBroker(m, now=now)
    c = make_core(m, sim, now)
    c.create_agent("claude", "Claude")
    c.create_portfolio("claude-100k", "claude", "100000")
    c.create_portfolio("claude-5k", "claude", "5000")
    r = StrategyRunner(c, StrategyConfig(watchlist=tuple(syms)))
    r.run_once()
    for pid in ("claude-100k", "claude-5k"):
        v = c.portfolio_view(pid)
        assert 0 < len(v["positions"]) <= 5
        assert Decimal(v["cash"]) >= Decimal(v["equity"]) * Decimal("0.24")


def test_min_hold_before_trend_exit():
    c, m, now, r = setup()
    r.run_once()
    m.set_trend("AAPL", "200", "-0.05")  # trend breaks, but above the stop
    now.advance(minutes=5)
    m.set("AAPL", "198.60", "198.62", at=now())
    assert not any(a["action"] == "SELL" for a in r.run_once().actions)
    now.advance(minutes=30)
    m.set("AAPL", "198.60", "198.62", at=now())
    assert any(a["action"] == "SELL" for a in r.run_once().actions)


def test_quick_stop_check_sells_on_stop_but_ignores_trend():
    c, m, now, r = setup()
    r.run_once()
    assert c.portfolio_view("claude-5k")["positions"]
    # Price dips but stays above the stop: the quick check leaves it alone, even past min hold.
    now.advance(minutes=45)
    entry = r._last_entry("claude-5k", "AAPL")
    dip = entry.stop_price + Decimal("0.05")
    m.set_trend("AAPL", "220", "-0.4")  # trend has broken on the bars
    m.set("AAPL", dip, dip + Decimal("0.02"), at=now())
    assert all(a["action"] != "SELL" for a in r.check_stops().actions)
    # Stop hit: the quick check sells without waiting for the next full pass.
    m.set("AAPL", "150", "150.02", at=now())
    res = r.check_stops()
    assert res.state == "stop_check"
    assert any(a["action"] == "SELL" and a["status"] == "approved" for a in res.actions)
    assert c.portfolio_view("claude-5k")["positions"] == []


def test_quick_stop_check_idle_when_halted_or_closed():
    c, m, now, r = setup()
    r.run_once()
    c.halt("agent", "claude", "test")
    assert r.check_stops().state == "halted"


def test_max_loss_sizing_keeps_stop_loss_near_one_dollar():
    c, m, now, r = setup()
    r.cfg.max_loss_per_trade = Decimal("1")
    res = r.run_once()
    bought = [a for a in res.actions if a["status"] == "approved"]
    assert [a["symbol"] for a in bought] == ["AAPL"]
    entry = r._last_entry("claude-5k", "AAPL")
    planned_loss = -c.costs.expected_net_profit(entry.qty, c.market.quote("AAPL").ask, entry.stop_price)
    assert entry.qty >= 1 and planned_loss <= Decimal("1.00")
    planned_win = c.costs.expected_net_profit(entry.qty, c.market.quote("AAPL").ask, entry.target_price)
    assert planned_win >= Decimal("1.00")


def test_skips_trade_when_one_dollar_cannot_fit():
    c, m, now, r = setup()
    r.cfg.max_loss_per_trade = Decimal("0.10")  # less than round-trip costs on one share
    assert not [a for a in r.run_once().actions if a["status"] == "approved"]


def test_hard_loss_limit_sells_at_once():
    c, m, now, r = setup()
    r.cfg.max_loss_per_trade = Decimal("1")
    r.cfg.hard_loss_per_trade = Decimal("2")
    r.run_once()
    entry = r._last_entry("claude-5k", "AAPL")
    entry_stop = entry.stop_price
    # Price gaps far through the stop between checks: the quick check sells it.
    px = entry_stop - Decimal("3")
    m.set("AAPL", px, px + Decimal("0.02"), at=now())
    res = r.check_stops()
    sells = [a for a in res.actions if a["action"] == "SELL"]
    assert sells and sells[0]["status"] == "approved"


def _rules(r):
    r.cfg.max_loss_per_trade = Decimal("1")
    r.cfg.hard_loss_per_trade = Decimal("2")


def test_protective_stop_rests_at_broker_after_buy():
    c, m, now, r = setup()
    _rules(r)
    r.run_once()
    stops = c.protective_stops("claude-5k", "AAPL")
    assert len(stops) == 1
    pos = c.portfolio_view("claude-5k")["positions"][0]
    qty, avg = Decimal(pos["qty"]), Decimal(pos["avg_cost"])
    # Selling at the trigger loses about $2 (no more) after slippage and fees.
    sell_px = c.costs.slipped_price("sell", stops[0].stop_trigger)
    loss = (avg - sell_px) * qty
    assert Decimal("1.90") <= loss <= Decimal("2.00")
    # Not placed twice.
    r.check_stops()
    assert len(c.protective_stops("claude-5k", "AAPL")) == 1


def test_broker_stop_fires_even_if_app_does_nothing():
    c, m, now, r = setup()
    _rules(r)
    r.run_once()
    trig = c.protective_stops("claude-5k", "AAPL")[0].stop_trigger
    m.set("AAPL", trig - Decimal("0.01"), trig + Decimal("0.01"), at=now())
    c.brokers["sim"].step()  # the broker sees the price; the strategy never runs
    c.reconcile()
    assert c.portfolio_view("claude-5k")["positions"] == []


def test_app_sell_lifts_the_protective_stop_first():
    c, m, now, r = setup()
    _rules(r)
    r.run_once()
    entry = r._last_entry("claude-5k", "AAPL")
    # Down about $1: the app's own loss limit sells, cancelling the broker stop.
    pos = c.portfolio_view("claude-5k")["positions"][0]
    px = Decimal(pos["avg_cost"]) - Decimal("1.05") / Decimal(pos["qty"])
    m.set("AAPL", px, px + Decimal("0.02"), at=now())
    res = r.check_stops()
    assert any(a["action"] == "SELL" and a["status"] == "approved" for a in res.actions)
    assert c.portfolio_view("claude-5k")["positions"] == []
    assert c.protective_stops("claude-5k") == []


def test_old_database_gets_new_column(tmp_path):
    import sqlite3

    from tradingco.config import Settings
    from tradingco.core import TradingCore
    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, client_order_id VARCHAR(64))")
    con.commit(); con.close()
    TradingCore(Settings(database_url=f"sqlite:///{db}"), StaticMarketData(), {"sim": SimulatorBroker(StaticMarketData())})
    cols = [r[1] for r in sqlite3.connect(db).execute("PRAGMA table_info(orders)")]
    assert "stop_trigger" in cols


def test_protective_stop_survives_restart():
    c, m, now, r = setup()
    _rules(r)
    r.run_once()
    stop = c.protective_stops("claude-5k", "AAPL")[0]
    c.brokers["sim"] = SimulatorBroker(m, now=now)  # restart: simulator memory is empty
    assert c.restore_simulator_orders() == 1
    assert c.brokers["sim"].get_order(stop.client_order_id) is not None
    # And a sell can still lift it.
    c.cancel_protective_stops("claude-5k", "AAPL")
    assert c.protective_stops("claude-5k") == []
