"""The interface every broker adapter implements."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from ..models import OrderStatus


class BrokerError(Exception):
    """The broker refused the request. Safe to treat as 'not placed'."""


class BrokerTimeout(Exception):
    """We don't know if the broker got the request. The reconciler decides."""


@dataclass(frozen=True)
class OrderRequest:
    client_order_id: str
    symbol: str
    side: str  # buy / sell
    qty: Decimal
    order_type: str  # market / limit / stop
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None  # trigger for a stop order


@dataclass(frozen=True)
class OrderState:
    client_order_id: str
    broker_order_id: str
    status: OrderStatus
    filled_qty: Decimal
    detail: str = ""


@dataclass(frozen=True)
class BrokerFill:
    broker_fill_id: str
    client_order_id: str
    symbol: str
    side: str
    qty: Decimal
    price: Decimal
    fees: Decimal
    at: datetime


class Broker(Protocol):
    name: str
    is_live: bool

    def submit(self, req: OrderRequest) -> OrderState:
        """Place an order. Must be idempotent on client_order_id."""

    def cancel(self, client_order_id: str) -> None: ...

    def get_order(self, client_order_id: str) -> OrderState | None:
        """None means the broker has never seen this order."""

    def fills(self, client_order_id: str) -> list[BrokerFill]:
        """Every confirmed fill (execution) for the order so far."""
