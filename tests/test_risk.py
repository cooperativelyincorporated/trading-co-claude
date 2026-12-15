"""Pure risk-engine tests, including the exact $0.99 vs $1.00 boundary."""

from __future__ import annotations

from decimal import Decimal

from conftest import OPEN_TIME
from tradingco.costs import CostModel
from tradingco.marketdata import AlwaysOpenClock, Quote
from tradingco.risk import RiskInput, RiskLimits, evaluate

NO_COSTS = CostModel(slippage_bps=Decimal("0"), sec_fee_rate=Decimal("0"), taf_per_share=Decimal("0"))


def inp(**kw) -> RiskInput:
    base = dict(
        action="BUY", symbol="AAPL", qty=Decimal("1"), order_type="market", limit_price=None,
        target_price=Decimal("201.02"), stop_price=None,
        quote=Quote("AAPL", Decimal("199.98"), Decimal("200.02"), Decimal("200"), OPEN_TIME, "test"),
        now=OPEN_TIME,
        limits=RiskLimits(
            max_position_pct=Decimal("100"), max_open_positions=8, daily_loss_halt_pct=Decimal("3"),
            min_expected_net_profit=Decimal("1.00"), max_orders_per_minute=10,
            min_share_price=Decimal("1"), allow_extended_hours=False, symbol_allowlist=None,
            max_quote_age_seconds=15),
        cash_available=Decimal("1000"), equity=Decimal("1000"), day_start_equity=Decimal("1000"),
        position_qty=Decimal("0"), position_value=Decimal("0"), sellable_qty=Decimal("0"),
        open_symbols=frozenset(), orders_last_minute=0, halts=(),
    )
    base.update(kw)
    return RiskInput(**base)


def test_one_dollar_exactly_passes():
    d = evaluate(inp(target_price=Decimal("201.02")), AlwaysOpenClock(), NO_COSTS)
    assert d.expected_net_profit == Decimal("1.00") and d.approved


def test_ninety_nine_cents_fails():
    d = evaluate(inp(target_price=Decimal("201.01")), AlwaysOpenClock(), NO_COSTS)
    assert d.expected_net_profit == Decimal("0.99") and not d.approved
    assert [c.name for c in d.failures] == ["expected_net_profit"]


def test_costs_are_subtracted():
    costs = CostModel(commission_per_share=Decimal("0.01"), commission_min=Decimal("1.00"),
                      slippage_bps=Decimal("0"), sec_fee_rate=Decimal("0"), taf_per_share=Decimal("0"))
    # $1.00 gross, minus $1 commission each way = -$1.00
    d = evaluate(inp(target_price=Decimal("201.02")), AlwaysOpenClock(), costs)
    assert d.expected_net_profit == Decimal("-1.00") and not d.approved


def test_stop_must_be_below_entry():
    d = evaluate(inp(stop_price=Decimal("205")), AlwaysOpenClock(), NO_COSTS)
    assert "stop_below_entry" in {c.name for c in d.failures}


def test_crossed_quote_fails_closed():
    q = Quote("AAPL", Decimal("201"), Decimal("200"), Decimal("200"), OPEN_TIME, "test")
    d = evaluate(inp(quote=q), AlwaysOpenClock(), NO_COSTS)
    assert "quote_sane" in {c.name for c in d.failures}


def test_far_away_limit_price_rejected():
    d = evaluate(inp(order_type="limit", limit_price=Decimal("150")), AlwaysOpenClock(), NO_COSTS)
    assert "limit_price_reasonable" in {c.name for c in d.failures}


def test_fractional_qty_rejected():
    d = evaluate(inp(qty=Decimal("0.5"), target_price=Decimal("210")), AlwaysOpenClock(), NO_COSTS)
    assert "qty_positive_whole" in {c.name for c in d.failures}


def test_max_open_positions():
    d = evaluate(inp(open_symbols=frozenset({"A", "B", "C", "D", "E", "F", "G", "H"})),
                 AlwaysOpenClock(), NO_COSTS)
    assert "max_open_positions" in {c.name for c in d.failures}
    d = evaluate(inp(open_symbols=frozenset({"AAPL", "B", "C", "D", "E", "F", "G", "H"})),
                 AlwaysOpenClock(), NO_COSTS)
    assert d.approved  # adding to an existing holding is fine
