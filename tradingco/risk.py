"""The risk engine: plain, deterministic code. No AI is involved here.

Every order from every agent, in every mode, passes through `evaluate`.
It fails closed: anything missing, stale or unclear is a "no".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from .costs import CostModel
from .marketdata import MarketClock, Quote
from .money import cents

LIMIT_PRICE_MAX_DEVIATION = Decimal("0.10")  # 10% from the mid


@dataclass(frozen=True)
class RiskLimits:
    max_position_pct: Decimal
    max_open_positions: int
    daily_loss_halt_pct: Decimal
    min_expected_net_profit: Decimal
    max_orders_per_minute: int
    min_share_price: Decimal
    allow_extended_hours: bool
    symbol_allowlist: tuple[str, ...] | None
    max_quote_age_seconds: int


@dataclass(frozen=True)
class RiskInput:
    action: str  # BUY or SELL
    symbol: str
    qty: Decimal
    order_type: str  # market or limit
    limit_price: Decimal | None
    target_price: Decimal | None
    stop_price: Decimal | None
    quote: Quote | None
    now: datetime
    limits: RiskLimits
    cash_available: Decimal  # cash minus cash reserved by open buys
    equity: Decimal  # cash + marked positions
    day_start_equity: Decimal
    position_qty: Decimal  # currently held in this symbol
    position_value: Decimal  # marked value of current holding in this symbol
    sellable_qty: Decimal  # held minus qty reserved by open sells
    open_symbols: frozenset[str]  # symbols held or with open buy orders
    orders_last_minute: int
    halts: tuple[str, ...]  # human-readable reasons for any active halt


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""


@dataclass
class RiskDecision:
    approved: bool
    checks: list[Check] = field(default_factory=list)
    entry_price_estimate: Decimal | None = None
    estimated_cost: Decimal | None = None  # cash needed for a buy, incl. fees
    expected_net_profit: Decimal | None = None

    @property
    def failures(self) -> list[Check]:
        return [c for c in self.checks if not c.ok]

    def report(self) -> dict:
        return {
            "approved": self.approved,
            "checks": [{"name": c.name, "ok": c.ok, "detail": c.detail} for c in self.checks],
            "entry_price_estimate": _s(self.entry_price_estimate),
            "estimated_cost": _s(self.estimated_cost),
            "expected_net_profit": _s(self.expected_net_profit),
        }


def _s(v):
    return None if v is None else str(v)


def evaluate(inp: RiskInput, clock: MarketClock, costs: CostModel) -> RiskDecision:
    checks: list[Check] = []
    dec = RiskDecision(approved=False, checks=checks)

    def check(name: str, ok: bool, detail: str = "") -> bool:
        checks.append(Check(name, bool(ok), detail))
        return bool(ok)

    lim = inp.limits
    action = inp.action.upper()

    # --- applies to every order ------------------------------------------
    check("not_halted", not inp.halts, "; ".join(inp.halts) or "no active halts")
    check(
        "rate_limit",
        inp.orders_last_minute < lim.max_orders_per_minute,
        f"{inp.orders_last_minute} orders in the last minute (max {lim.max_orders_per_minute})",
    )
    check(
        "market_open",
        clock.is_open(inp.now, extended=lim.allow_extended_hours),
        "market is open" if clock.is_open(inp.now, lim.allow_extended_hours) else "market is closed",
    )
    if lim.symbol_allowlist is not None:
        check("symbol_allowed", inp.symbol in lim.symbol_allowlist, inp.symbol)
    check("qty_positive_whole", inp.qty > 0 and inp.qty == inp.qty.to_integral_value(),
          f"qty {inp.qty}")
    check("order_type", inp.order_type in {"market", "limit"}, inp.order_type)
    if inp.order_type == "limit":
        check("limit_price_given", inp.limit_price is not None and inp.limit_price > 0,
              str(inp.limit_price))

    # --- quote checks (fail closed) --------------------------------------
    q = inp.quote
    have_quote = check("quote_available", q is not None, "no quote" if q is None else q.source)
    if have_quote:
        age = (inp.now - q.at).total_seconds()
        check("quote_fresh", 0 <= age <= lim.max_quote_age_seconds,
              f"quote is {age:.1f}s old (max {lim.max_quote_age_seconds}s)")
        sane = q.bid > 0 and q.ask > 0 and q.ask >= q.bid
        check("quote_sane", sane, f"bid {q.bid} ask {q.ask}")
        if sane and inp.order_type == "limit" and inp.limit_price:
            dev = abs(inp.limit_price - q.mid) / q.mid
            check("limit_price_reasonable", dev <= LIMIT_PRICE_MAX_DEVIATION,
                  f"limit is {dev * 100:.1f}% from mid")

    if action == "BUY":
        _buy_checks(inp, q if have_quote else None, costs, dec, check)
    elif action == "SELL":
        check("no_short_selling", inp.qty <= inp.sellable_qty,
              f"selling {inp.qty}, can sell {inp.sellable_qty}")
    else:
        check("action_valid", False, f"unknown action {action}")

    dec.approved = all(c.ok for c in checks)
    return dec


def _buy_checks(inp: RiskInput, q: Quote | None, costs: CostModel, dec: RiskDecision, check):
    lim = inp.limits

    # Daily loss halt: no new entries after losing too much today.
    floor = inp.day_start_equity * (1 - lim.daily_loss_halt_pct / 100)
    check("daily_loss_limit", inp.equity > floor,
          f"equity {cents(inp.equity)} vs today's floor {cents(floor)}")

    if q is None or not (q.ask > 0):
        check("entry_price_known", False, "no usable ask price")
        return

    entry = inp.limit_price if inp.order_type == "limit" and inp.limit_price else q.ask
    entry = min(entry, q.ask) if inp.order_type == "limit" else entry
    dec.entry_price_estimate = entry

    check("min_share_price", entry >= lim.min_share_price,
          f"{entry} vs minimum {lim.min_share_price}")

    if inp.stop_price is not None:
        check("stop_below_entry", inp.stop_price < entry, f"stop {inp.stop_price}, entry {entry}")

    # Your $1 rule: expected net profit after round-trip costs.
    if inp.target_price is None:
        check("expected_net_profit", False, "no target price given, so profit can't be estimated")
    else:
        net = costs.expected_net_profit(inp.qty, entry, inp.target_price)
        dec.expected_net_profit = net
        check("expected_net_profit", net >= lim.min_expected_net_profit,
              f"expected net ${net} after costs (minimum ${lim.min_expected_net_profit})")

    # Cash only.
    buy_px = costs.slipped_price("buy", entry)
    est_cost = cents(buy_px * inp.qty + costs.fees("buy", inp.qty, buy_px))
    dec.estimated_cost = est_cost
    check("cash_only", est_cost <= inp.cash_available,
          f"needs ${est_cost}, available ${cents(inp.cash_available)}")

    # Position size vs equity.
    cap = inp.equity * lim.max_position_pct / 100
    after = inp.position_value + est_cost
    check("max_position_size", after <= cap,
          f"position would be ${cents(after)}, cap ${cents(cap)} ({lim.max_position_pct}%)")

    # Number of distinct holdings.
    is_new = inp.symbol not in inp.open_symbols
    count = len(inp.open_symbols) + (1 if is_new else 0)
    check("max_open_positions", count <= lim.max_open_positions,
          f"{count} positions (max {lim.max_open_positions})")

