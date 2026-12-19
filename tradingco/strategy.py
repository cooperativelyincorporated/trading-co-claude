"""Market-hours strategy runner (paper).

Wakes every few minutes. While the market is open it looks for trend
entries on a watchlist and manages exits; shortly before the close it sells
everything it holds and stops for the day. Every order goes through the same
proposal path and risk engine as any agent, so cash-only, the $1 rule,
halts and the daily loss limit all apply.

Strategy (deliberately simple and explainable, 5-minute bars):
  entry   close > SMA20 > SMA50, up over the last hour, not stretched more
          than 3 ATR above SMA20, at most one entry per symbol per day
  stop    entry - 1.5 ATR        target  entry + 2.5 ATR
  exit    target or stop hit (checked every ~20 s between full passes, so a
          fast drop sells near the stop instead of up to 5 minutes later),
          close falls below SMA20, or 10 min before close
  size    risk 1% of equity to the stop, capped by the position limit and cash;
          at most 5 holdings and always 25% of equity kept in cash
  churn   the "trend broke" exit waits 30 minutes after entry
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from decimal import ROUND_DOWN, Decimal

from .core import ProposalIn, TradingCore
from .marketdata import NY
from .models import Proposal, ProposalStatus

log = logging.getLogger("tradingco.strategy")

DEFAULT_WATCHLIST = ("SPY", "QQQ", "AAPL", "MSFT", "NVDA", "AMZN", "GOOGL", "META", "AVGO", "AMD")


@dataclass
class StrategyConfig:
    agent_id: str = "claude"
    watchlist: tuple[str, ...] = DEFAULT_WATCHLIST
    flatten_minutes_before_close: int = 10
    risk_per_trade_pct: Decimal = Decimal("1")
    stop_atr: Decimal = Decimal("1.5")
    target_atr: Decimal = Decimal("2.5")
    max_stretch_atr: Decimal = Decimal("3")
    portfolios: tuple[str, ...] | None = None  # default: all of the agent's portfolios
    min_cash_pct: Decimal = Decimal("25")  # never invest the last 25% of equity
    max_positions: int = 5  # fewer than the portfolio limit: the watchlist is closely related
    min_hold_minutes: int = 30  # don't exit on "trend broke" sooner than this (stop/target still apply)
    # Marcus's loss rule: hitting the stop should cost about this much after costs...
    max_loss_per_trade: Decimal | None = None
    # ...and any position down this much (at the current bid, after costs) is sold at once.
    hard_loss_per_trade: Decimal | None = None


@dataclass
class RunResult:
    state: str  # closed / halted / flattening / trading
    actions: list[dict] = field(default_factory=list)


def sma(values: list[Decimal], n: int) -> Decimal:
    return sum(values[-n:], Decimal(0)) / n


def atr(bars: list[dict], n: int = 14) -> Decimal:
    trs = []
    for prev, b in zip(bars[-n - 1:-1], bars[-n:]):
        trs.append(max(b["h"] - b["l"], abs(b["h"] - prev["c"]), abs(b["l"] - prev["c"])))
    return sum(trs, Decimal(0)) / len(trs) if trs else Decimal(0)


def minutes_to_close(clock, now: datetime) -> float | None:
    if hasattr(clock, "minutes_to_close"):
        return clock.minutes_to_close(now)
    local = now.astimezone(NY)
    close = datetime.combine(local.date(), time(16, 0), tzinfo=NY)
    return (close - local).total_seconds() / 60


class StrategyRunner:
    def __init__(self, core: TradingCore, cfg: StrategyConfig | None = None) -> None:
        self.core = core
        self.cfg = cfg or StrategyConfig()
        self._summary_day = None

    def portfolios(self) -> list[str]:
        mine = self.core.portfolios_for(self.cfg.agent_id)
        return [p for p in mine if self.cfg.portfolios is None or p in self.cfg.portfolios]

    # ------------------------------------------------------------------
    def run_once(self) -> RunResult:
        now = self.core.now()
        if not self.core.clock.is_open(now):
            self._daily_summary(now)
            return RunResult("closed")
        halts = {(h["scope"], h["target"]) for h in self.core.list_halts()}
        if ("global", "*") in halts or ("agent", self.cfg.agent_id) in halts:
            return RunResult("halted")
        mtc = minutes_to_close(self.core.clock, now)
        res = RunResult("trading")
        if mtc is not None and mtc <= self.cfg.flatten_minutes_before_close:
            res.state = "flattening"
            for pid in self.portfolios():
                for pos in self.core.portfolio_view(pid)["positions"]:
                    res.actions.append(self._sell(pid, pos, "end of day: flat before the close", now))
            return res
        for pid in self.portfolios():
            res.actions.extend(self._manage_exits(pid, now))
            res.actions.extend(self._look_for_entries(pid, now))
            res.actions.extend(self._ensure_protective_stops(pid))
        return res

    def check_stops(self) -> RunResult:
        """Quick pass between full runs: only stop and target exits, quotes only."""
        now = self.core.now()
        if not self.core.clock.is_open(now):
            return RunResult("closed")
        halts = {(h["scope"], h["target"]) for h in self.core.list_halts()}
        if ("global", "*") in halts or ("agent", self.cfg.agent_id) in halts:
            return RunResult("halted")
        res = RunResult("stop_check")
        for pid in self.portfolios():
            res.actions.extend(self._manage_exits(pid, now, stops_only=True))
            res.actions.extend(self._ensure_protective_stops(pid))
        return res

    def _ensure_protective_stops(self, pid: str) -> list[dict]:
        """Keep a stop order resting at the broker for every holding, set where
        selling would lose about hard_loss_per_trade. It still works if this app
        is down; the app's own exit at max_loss_per_trade normally fires first."""
        hard = self.cfg.hard_loss_per_trade
        if hard is None:
            return []
        out = []
        bps = self.core.costs.slippage_bps / Decimal("10000")
        for pos in self.core.portfolio_view(pid)["positions"]:
            sym, qty, avg = pos["symbol"], Decimal(pos["qty"]), Decimal(pos["avg_cost"])
            existing = self.core.protective_stops(pid, sym)
            if len(existing) == 1 and existing[0].qty == qty:
                continue
            if existing:
                self.core.cancel_protective_stops(pid, sym)
            trigger = ((avg - hard / qty) / (1 - bps)).quantize(Decimal("0.01"), rounding="ROUND_UP")
            q = self.core.market.quote(sym)
            if q is None or trigger <= 0 or trigger >= q.bid:
                continue  # already past it: the loss-limit exit sells instead
            try:
                o = self.core.place_protective_stop(pid, sym, qty, trigger, note=f"hard stop: about -{hard} on {qty} {sym}")
                out.append({"portfolio_id": pid, "action": "STOP", "symbol": sym, "qty": str(qty),
                            "stop": str(trigger), "status": str(o.status)})
            except Exception as exc:  # never let this stop the run
                log.warning("protective stop for %s %s failed: %s", pid, sym, exc)
        return out

    # ------------------------------------------------------------------
    def _manage_exits(self, pid: str, now: datetime, stops_only: bool = False) -> list[dict]:
        out = []
        for pos in self.core.portfolio_view(pid)["positions"]:
            sym = pos["symbol"]
            q = self.core.market.quote(sym)
            if q is None:
                continue
            entry = self._last_entry(pid, sym)
            reason = None
            hard = self.cfg.hard_loss_per_trade
            qty, avg = Decimal(pos["qty"]), Decimal(pos["avg_cost"])
            unreal = (self.core.costs.slipped_price("sell", q.bid) - avg) * qty
            soft = self.cfg.max_loss_per_trade
            if hard is not None and unreal <= -hard:
                reason = f"hard loss limit: down {-unreal:.2f} (limit {hard})"
            elif soft is not None and unreal <= -soft:
                reason = f"loss limit: down {-unreal:.2f} (limit {soft})"
            elif entry is not None and entry.target_price and q.bid >= entry.target_price:
                reason = f"target {entry.target_price} reached (bid {q.bid})"
            elif entry is not None and entry.stop_price and q.bid <= entry.stop_price:
                reason = f"stop {entry.stop_price} hit (bid {q.bid})"
            elif stops_only:
                pass
            elif entry is None or now - entry.created_at >= timedelta(minutes=self.cfg.min_hold_minutes):
                bars = self._bars(sym)
                if len(bars) >= 20 and bars[-1]["c"] < sma([b["c"] for b in bars], 20):
                    reason = "trend broke: price closed below its 20-bar average"
            if reason:
                out.append(self._sell(pid, pos, reason, now))
        return out

    def _look_for_entries(self, pid: str, now: datetime) -> list[dict]:
        view = self.core.portfolio_view(pid)
        held = {p["symbol"] for p in view["positions"]}
        lim = view["limits"]
        max_pos = min(lim["max_open_positions"], self.cfg.max_positions)
        if len(held) >= max_pos:
            return []
        traded_today = self._symbols_bought_today(pid, now)
        out = []
        for sym in self.cfg.watchlist:
            if sym in held or sym in traded_today:
                continue
            sig = self._signal(sym)
            if sig is None:
                continue
            view = self.core.portfolio_view(pid)  # cash changes as we buy
            q = self.core.market.quote(sym)
            if q is None or q.ask <= 0:
                continue
            a = sig["atr"]
            stop = (q.ask - self.cfg.stop_atr * a).quantize(Decimal("0.01"))
            target = (q.ask + self.cfg.target_atr * a).quantize(Decimal("0.01"))
            equity = Decimal(view["equity"])
            by_risk = equity * self.cfg.risk_per_trade_pct / 100 / (q.ask - stop)
            if self.cfg.max_loss_per_trade is not None:
                sized = self._size_for_max_loss(q.ask, stop, a)
                if sized is None:
                    continue
                by_risk, stop = sized
            by_cap = equity * Decimal(lim["max_position_pct"]) / 100 * Decimal("0.97") / q.ask
            spendable = Decimal(view["cash_available"]) - equity * self.cfg.min_cash_pct / 100
            by_cash = spendable / q.ask
            qty = min(by_risk, by_cap, by_cash).to_integral_value(rounding=ROUND_DOWN)
            if qty < 1:
                continue
            thesis = (f"Uptrend on 5-min bars: close {sig['close']} > SMA20 {sig['sma20']:.2f} > "
                      f"SMA50 {sig['sma50']:.2f}; up {sig['hour_change_pct']:.2f}% in the last hour. "
                      f"Stop {stop}, target {target} (2.5 ATR).")
            prop = self.core.submit_proposal(self.cfg.agent_id, ProposalIn(
                portfolio_id=pid, action="BUY", symbol=sym, qty=qty, target_price=target, stop_price=stop,
                confidence=Decimal("0.55"), thesis=thesis,
                idempotency_key=f"{pid}-{sym}-{now.astimezone(NY):%Y%m%d}-buy"))
            out.append(_summ(prop))
            if len(held) + sum(1 for x in out if x["status"] == "approved") >= max_pos:
                break
        return out

    def _size_for_max_loss(self, ask: Decimal, stop: Decimal, a: Decimal) -> tuple[Decimal, Decimal] | None:
        """Shares and stop so that selling at the stop loses about max_loss after costs.

        If even one share at the normal 1.5 ATR stop would lose more, the stop is
        pulled in to fit one share, but never closer than 0.5 ATR (tighter than
        that, ordinary noise would trigger it); otherwise the trade is skipped.
        """
        costs, cap = self.core.costs, self.cfg.max_loss_per_trade
        per_share = -costs.expected_net_profit(Decimal(1), ask, stop)
        if per_share > 0 and cap / per_share >= 1:
            return (cap / per_share).to_integral_value(rounding=ROUND_DOWN), stop
        round_trip = -costs.expected_net_profit(Decimal(1), ask, ask)
        room = cap - round_trip
        if room < Decimal("0.5") * a or room <= Decimal("0.01"):
            return None
        return Decimal(1), (ask - room).quantize(Decimal("0.01"), rounding="ROUND_UP")

    def _signal(self, sym: str) -> dict | None:
        bars = self._bars(sym)
        if len(bars) < 51:
            return None
        closes = [b["c"] for b in bars]
        s20, s50, a = sma(closes, 20), sma(closes, 50), atr(bars)
        c, hour_ago = closes[-1], closes[-13]
        if a <= 0 or not (c > s20 > s50) or c <= hour_ago:
            return None
        if c - s20 > self.cfg.max_stretch_atr * a:
            return None
        return {"close": c, "sma20": s20, "sma50": s50, "atr": a,
                "hour_change_pct": (c - hour_ago) / hour_ago * 100}

    # ------------------------------------------------------------------
    def _sell(self, pid: str, pos: dict, reason: str, now: datetime) -> dict:
        prop = self.core.submit_proposal(self.cfg.agent_id, ProposalIn(
            portfolio_id=pid, action="SELL", symbol=pos["symbol"], qty=Decimal(pos["qty"]), thesis=reason,
            idempotency_key=f"{pid}-{pos['symbol']}-{now:%Y%m%d%H%M}-sell"))
        return _summ(prop)

    def _bars(self, sym: str) -> list[dict]:
        fn = getattr(self.core.market, "bars", None)
        return fn(sym) if fn else []

    def _last_entry(self, pid: str, sym: str) -> Proposal | None:
        from sqlalchemy import select
        with self.core.Session() as s:
            return s.scalar(select(Proposal).where(
                Proposal.portfolio_id == pid, Proposal.symbol == sym, Proposal.action == "BUY",
                Proposal.status == ProposalStatus.APPROVED.value).order_by(Proposal.id.desc()).limit(1))

    def _symbols_bought_today(self, pid: str, now: datetime) -> set[str]:
        from sqlalchemy import select
        start = datetime.combine(now.astimezone(NY).date(), time(0, 0), tzinfo=NY)
        with self.core.Session() as s:
            return set(s.scalars(select(Proposal.symbol).where(
                Proposal.portfolio_id == pid, Proposal.action == "BUY",
                Proposal.status == ProposalStatus.APPROVED.value, Proposal.created_at >= start)))

    def _daily_summary(self, now: datetime) -> None:
        day = now.astimezone(NY).date()
        if self._summary_day == day or now.astimezone(NY).time() < time(16, 0):
            return
        self._summary_day = day
        rows = [r for r in self.core.standings() if r["agent_id"] == self.cfg.agent_id]
        with self.core.Session.begin() as s:
            self.core._audit(s, "system", "daily_summary", ref=str(day), data={"portfolios": rows})


def _summ(p: Proposal) -> dict:
    failed = [c["detail"] for c in (p.risk_report or {}).get("checks", []) if not c["ok"]]
    return {"proposal_id": p.id, "portfolio_id": p.portfolio_id, "action": p.action, "symbol": p.symbol,
            "qty": str(p.qty), "status": str(p.status), "why_not": failed}


def start_strategy_loop(core: TradingCore, cfg: StrategyConfig, every_seconds: float = 300,
                        stop_check_seconds: float = 20):
    """Full pass every `every_seconds`; stop/target-only checks every `stop_check_seconds`."""
    import threading
    import time as _time

    runner = StrategyRunner(core, cfg)
    stop = threading.Event()
    tick = min(stop_check_seconds, every_seconds) if stop_check_seconds > 0 else every_seconds

    def loop():
        last_full = None
        while True:
            try:
                mono = _time.monotonic()
                if last_full is None or mono - last_full >= every_seconds - 0.5:
                    last_full = mono
                    res = runner.run_once()
                else:
                    res = runner.check_stops()
                if res.actions:
                    with core.Session.begin() as s:
                        core._audit(s, cfg.agent_id, "strategy_run", data={"state": res.state, "actions": res.actions})
            except Exception:
                log.exception("strategy run failed")
            if stop.wait(tick):
                return

    threading.Thread(target=loop, name=f"strategy-{cfg.agent_id}", daemon=True).start()
    return stop

