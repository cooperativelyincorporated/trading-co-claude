"""Promotion: simulator -> Alpaca paper, and back.

Every portfolio starts on the simulator (real quotes, pretend fills). Once a
day after the close, this review looks at each portfolio's last week:

  promote  sim -> alpaca_paper when, over the last `window_days` calendar days,
           it has traded on at least `min_trading_days` days with at least
           `min_closing_trades` closing trades, made money after fees, never
           fell more than `max_drawdown_pct` of starting cash below its best
           point, first traded at least `window_days` ago, is not halted, and
           there is room left in the shared Alpaca paper budget.
  demote   alpaca_paper -> sim when its realized P&L since promotion is down
           more than `demote_loss_pct` of starting cash, or it is halted.

A portfolio only switches when it is flat (no positions, no open orders), so
nothing is ever split between brokers. Paper only: this never touches a live
broker or a live mode. Every decision is written to the audit log.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import select

from .core import TradingCore
from .marketdata import NY
from .models import AuditEvent, Fill, Mode, Portfolio, Position

log = logging.getLogger("tradingco.promotion")

SIM, PAPER = "sim", "alpaca_paper"


@dataclass
class PromotionRules:
    window_days: int = 7
    min_trading_days: int = 4
    min_closing_trades: int = 10
    max_drawdown_pct: Decimal = Decimal("3")
    max_starting_cash: Decimal = Decimal("5000")  # only small portfolios move to the shared account
    paper_budget: Decimal = Decimal("20000")  # total starting cash allowed on Alpaca paper
    demote_loss_pct: Decimal = Decimal("3")
    review_after: time = time(16, 15)  # New York time


def _closing_fills(s, pid: str, since: datetime | None = None) -> list[Fill]:
    q = select(Fill).where(Fill.portfolio_id == pid, Fill.side == "sell")
    if since is not None:
        q = q.where(Fill.filled_at >= since)
    return list(s.scalars(q.order_by(Fill.filled_at)))


def _max_drawdown(fills: list[Fill]) -> Decimal:
    peak = cum = dd = Decimal(0)
    for f in fills:
        cum += f.realized_pnl
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    return dd


class PromotionReview:
    def __init__(self, core: TradingCore, rules: PromotionRules | None = None) -> None:
        self.core = core
        self.rules = rules or PromotionRules()
        self._reviewed_day = None

    def due(self, now: datetime) -> bool:
        local = now.astimezone(NY)
        return (self._reviewed_day != local.date() and local.time() >= self.rules.review_after
                and not self.core.clock.is_open(now))

    def maybe_run(self) -> list[dict] | None:
        now = self.core.now()
        if not self.due(now):
            return None
        self._reviewed_day = now.astimezone(NY).date()
        return self.run(now)

    def run(self, now: datetime | None = None) -> list[dict]:
        now = now or self.core.now()
        if PAPER not in self.core.brokers:
            return []
        r = self.rules
        halted = {(h["scope"], h["target"]) for h in self.core.list_halts()}
        decisions = []
        with self.core.Session.begin() as s:
            ports = list(s.scalars(select(Portfolio).order_by(Portfolio.id)))
            used = sum((p.starting_cash for p in ports if p.broker == PAPER), Decimal(0))
            for p in ports:
                if Mode(p.mode) != Mode.PAPER_AUTO and Mode(p.mode) != Mode.ASSISTED:
                    continue  # never touch live modes
                is_halted = (("portfolio", p.id) in halted or ("agent", p.agent_id) in halted
                             or ("global", "*") in halted)
                flat = (s.scalar(select(Position).where(Position.portfolio_id == p.id).limit(1)) is None
                        and not self.core._open_orders(s, p.id))
                if p.broker == SIM:
                    d = self._promotion_check(s, p, now, is_halted, flat, used)
                    if d["promote"]:
                        p.broker = PAPER
                        used += p.starting_cash
                        self.core._audit(s, "system", "promoted_to_alpaca_paper", portfolio_id=p.id, data=d)
                        decisions.append(d)
                    elif d.get("eligible_but") is not None:
                        decisions.append(d)
                elif p.broker == PAPER:
                    d = self._demotion_check(s, p, is_halted, flat)
                    if d["demote"]:
                        p.broker = SIM
                        used -= p.starting_cash
                        self.core._audit(s, "system", "demoted_to_sim", portfolio_id=p.id, data=d)
                        decisions.append(d)
        for d in decisions:
            log.info("promotion review: %s", d)
        return decisions

    # ------------------------------------------------------------------
    def _promotion_check(self, s, p: Portfolio, now: datetime, halted: bool, flat: bool,
                         used: Decimal) -> dict:
        r = self.rules
        since = now - timedelta(days=r.window_days)
        all_fills = _closing_fills(s, p.id)
        window = [f for f in all_fills if f.filled_at >= since]
        days = {f.filled_at.astimezone(NY).date() for f in window}
        pnl = sum((f.realized_pnl for f in window), Decimal(0))
        dd = _max_drawdown(window)
        d = {"portfolio_id": p.id, "promote": False, "closing_trades": len(window),
             "trading_days": len(days), "pnl": str(pnl), "max_drawdown": str(dd)}
        reasons = []
        if not all_fills or all_fills[0].filled_at > since:
            reasons.append(f"has not traded for {r.window_days} days yet")
        if len(days) < r.min_trading_days:
            reasons.append(f"traded on {len(days)} of the {r.min_trading_days} days needed")
        if len(window) < r.min_closing_trades:
            reasons.append(f"{len(window)} closing trades, needs {r.min_closing_trades}")
        if pnl <= 0:
            reasons.append(f"P&L for the week is {pnl}")
        if dd > p.starting_cash * r.max_drawdown_pct / 100:
            reasons.append(f"drawdown {dd} is over {r.max_drawdown_pct}% of starting cash")
        if reasons:
            d["why_not"] = reasons
            return d
        # It earned it; now the practical checks.
        blockers = []
        if p.starting_cash > r.max_starting_cash:
            blockers.append(f"starting cash over {r.max_starting_cash}; stays on the simulator")
        if used + p.starting_cash > r.paper_budget:
            blockers.append(f"Alpaca paper budget full ({used} of {r.paper_budget} used)")
        if halted:
            blockers.append("halted")
        if not flat:
            blockers.append("still holding positions or open orders")
        if blockers:
            d["eligible_but"] = blockers
            return d
        d["promote"] = True
        return d

    def _demotion_check(self, s, p: Portfolio, halted: bool, flat: bool) -> dict:
        r = self.rules
        promoted_at = s.scalar(select(AuditEvent.at).where(
            AuditEvent.portfolio_id == p.id, AuditEvent.kind == "promoted_to_alpaca_paper")
            .order_by(AuditEvent.id.desc()).limit(1))
        fills = _closing_fills(s, p.id, promoted_at)
        pnl = sum((f.realized_pnl for f in fills), Decimal(0))
        d = {"portfolio_id": p.id, "demote": False, "pnl_since_promotion": str(pnl)}
        why = []
        if pnl < -(p.starting_cash * r.demote_loss_pct / 100):
            why.append(f"down {-pnl} since promotion, over {r.demote_loss_pct}% of starting cash")
        if halted:
            why.append("halted")
        if why and flat:
            d["demote"] = True
            d["why"] = why
        elif why:
            d["pending_until_flat"] = why
        return d


def start_promotion_loop(core: TradingCore, rules: PromotionRules, every_seconds: float = 300):
    import threading

    review = PromotionReview(core, rules)
    stop = threading.Event()

    def loop():
        while True:
            try:
                review.maybe_run()
            except Exception:
                log.exception("promotion review failed")
            if stop.wait(every_seconds):
                return

    threading.Thread(target=loop, name="promotion", daemon=True).start()
    return stop
