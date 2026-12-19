"""Built-in paper broker.

Fills against real quotes (from whatever MarketData it is given) with the
same cost model the risk engine uses, so every agent's portfolio is fully
separate. Test hooks let us force partial fills, rejections and timeouts.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Callable

from ..costs import CostModel
from ..marketdata import MarketData
from ..models import OrderStatus
from ..money import cents
from .base import BrokerError, BrokerFill, BrokerTimeout, OrderRequest, OrderState

TERMINAL = {OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.REJECTED, OrderStatus.EXPIRED}


@dataclass
class _SimOrder:
    req: OrderRequest
    broker_order_id: str
    status: OrderStatus = OrderStatus.SUBMITTED
    filled_qty: Decimal = Decimal("0")
    fills: list[BrokerFill] = field(default_factory=list)
    detail: str = ""


class SimulatorBroker:
    is_live = False

    def __init__(
        self,
        market: MarketData,
        costs: CostModel | None = None,
        now: Callable[[], datetime] | None = None,
        name: str = "sim",
    ) -> None:
        self.name = name
        self.market = market
        self.costs = costs or CostModel()
        self.now = now or (lambda: datetime.now(timezone.utc))
        self._orders: dict[str, _SimOrder] = {}
        # Test hooks.
        self.partial_fill_fraction: Decimal | None = None  # e.g. Decimal("0.5")
        self.timeout_next_submit: str | None = None  # "before" or "after" recording
        self.reject_next_submit: str | None = None
        self.hold_fills = False  # accept orders but don't fill until step()

    # -- Broker interface --------------------------------------------------
    def submit(self, req: OrderRequest) -> OrderState:
        if req.client_order_id in self._orders:  # idempotent
            return self._state(self._orders[req.client_order_id])
        if self.reject_next_submit:
            reason, self.reject_next_submit = self.reject_next_submit, None
            raise BrokerError(reason)
        if self.timeout_next_submit == "before":
            self.timeout_next_submit = None
            raise BrokerTimeout("simulated timeout before the broker recorded the order")
        # Derived from the client order id (unique in our database), so ids and
        # fill ids never repeat across restarts.
        o = _SimOrder(req=req, broker_order_id=f"sim-{req.client_order_id}")
        self._orders[req.client_order_id] = o
        if not self.hold_fills:
            self._try_fill(o)
        if self.timeout_next_submit == "after":
            self.timeout_next_submit = None
            raise BrokerTimeout("simulated timeout after the broker recorded the order")
        return self._state(o)

    def cancel(self, client_order_id: str) -> None:
        o = self._orders.get(client_order_id)
        if o is None:
            raise BrokerError("unknown order")
        if o.status not in TERMINAL:
            o.status = OrderStatus.CANCELED

    def get_order(self, client_order_id: str) -> OrderState | None:
        o = self._orders.get(client_order_id)
        return None if o is None else self._state(o)

    def fills(self, client_order_id: str) -> list[BrokerFill]:
        o = self._orders.get(client_order_id)
        return [] if o is None else list(o.fills)

    # -- Simulation ----------------------------------------------------------
    def step(self) -> None:
        """Try to fill every open order against current quotes."""
        self.hold_fills = False
        for o in self._orders.values():
            if o.status not in TERMINAL:
                self._try_fill(o)

    def _try_fill(self, o: _SimOrder) -> None:
        req = o.req
        q = self.market.quote(req.symbol)
        if q is None:
            return
        px = q.ask if req.side == "buy" else q.bid
        if px <= 0:
            return
        if req.order_type == "stop":
            # Resting stop: becomes a market order once the price trades through it.
            if req.side == "sell" and px > req.stop_price:
                return
            if req.side == "buy" and px < req.stop_price:
                return
        if req.order_type == "limit":
            if req.side == "buy" and px > req.limit_price:
                return
            if req.side == "sell" and px < req.limit_price:
                return
        price = self.costs.slipped_price(req.side, px)
        if req.order_type == "limit":
            price = min(price, req.limit_price) if req.side == "buy" else max(price, req.limit_price)
        price = price.quantize(Decimal("0.0001"))
        remaining = req.qty - o.filled_qty
        qty = remaining
        if self.partial_fill_fraction is not None and o.filled_qty == 0:
            qty = max(Decimal("1"), (req.qty * self.partial_fill_fraction).to_integral_value())
            qty = min(qty, remaining)
        fees = self.costs.fees(req.side, qty, price)
        o.fills.append(
            BrokerFill(
                broker_fill_id=f"{o.broker_order_id}-f{len(o.fills) + 1}",
                client_order_id=req.client_order_id,
                symbol=req.symbol,
                side=req.side,
                qty=qty,
                price=price,
                fees=cents(fees),
                at=self.now(),
            )
        )
        o.filled_qty += qty
        o.status = OrderStatus.FILLED if o.filled_qty >= req.qty else OrderStatus.PARTIALLY_FILLED

    def _state(self, o: _SimOrder) -> OrderState:
        return OrderState(
            client_order_id=o.req.client_order_id,
            broker_order_id=o.broker_order_id,
            status=o.status,
            filled_qty=o.filled_qty,
            detail=o.detail,
        )
