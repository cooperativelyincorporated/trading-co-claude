"""Trading cost model, used for the $1 expected-net-profit rule and the simulator.

Deliberately conservative: it is better to refuse a marginal trade than to
count on costs that turn out higher.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .money import ZERO, D, cents


@dataclass(frozen=True)
class CostModel:
    commission_per_share: Decimal = Decimal("0")
    commission_min: Decimal = Decimal("0")
    # Extra slippage beyond the quoted spread, in basis points of price.
    slippage_bps: Decimal = Decimal("5")
    # US regulatory fees on sells (SEC fee + FINRA TAF), approximated.
    sec_fee_rate: Decimal = Decimal("0.0000278")
    taf_per_share: Decimal = Decimal("0.000166")
    taf_max: Decimal = Decimal("8.30")

    def commission(self, qty: Decimal) -> Decimal:
        if qty <= 0:
            return ZERO
        return max(self.commission_min, self.commission_per_share * qty)

    def regulatory_fees(self, side: str, qty: Decimal, price: Decimal) -> Decimal:
        if side != "sell" or qty <= 0:
            return ZERO
        sec = self.sec_fee_rate * qty * price
        taf = min(self.taf_max, self.taf_per_share * qty)
        return cents(sec + taf)

    def fees(self, side: str, qty: Decimal, price: Decimal) -> Decimal:
        return cents(self.commission(qty) + self.regulatory_fees(side, qty, price))

    def slipped_price(self, side: str, price: Decimal) -> Decimal:
        adj = price * self.slippage_bps / Decimal("10000")
        return price + adj if side == "buy" else price - adj

    def expected_net_profit(
        self, qty: Decimal, entry_price: Decimal, exit_price: Decimal
    ) -> Decimal:
        """Profit of buying qty at entry and selling at exit, after all costs.

        entry_price should already be what we expect to pay (ask or limit);
        slippage is applied on both legs on top.
        """
        qty, entry_price, exit_price = D(qty), D(entry_price), D(exit_price)
        buy_px = self.slipped_price("buy", entry_price)
        sell_px = self.slipped_price("sell", exit_price)
        gross = (sell_px - buy_px) * qty
        costs = self.fees("buy", qty, buy_px) + self.fees("sell", qty, sell_px)
        return cents(gross - costs)
