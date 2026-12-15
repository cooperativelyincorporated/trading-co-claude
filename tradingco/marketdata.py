"""Quotes and the market clock."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timezone
from decimal import Decimal
from typing import Protocol
from zoneinfo import ZoneInfo

from .money import D

NY = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class Quote:
    symbol: str
    bid: Decimal
    ask: Decimal
    last: Decimal
    at: datetime  # when the quote was observed by the data source (UTC)
    source: str = "unknown"

    @property
    def mid(self) -> Decimal:
        if self.bid > 0 and self.ask > 0:
            return (self.bid + self.ask) / 2
        return self.last

    def snapshot(self) -> dict:
        return {
            "symbol": self.symbol,
            "bid": str(self.bid),
            "ask": str(self.ask),
            "last": str(self.last),
            "at": self.at.isoformat(),
            "source": self.source,
        }


class MarketData(Protocol):
    def quote(self, symbol: str) -> Quote | None:
        """Latest quote, or None if unavailable. Never invent a price."""


class MarketClock(Protocol):
    def is_open(self, now: datetime, extended: bool = False) -> bool: ...


class StaticMarketData:
    """In-memory quotes, used by tests and the simulator demo."""

    def __init__(self) -> None:
        self._quotes: dict[str, Quote] = {}

    def set(self, symbol: str, bid, ask, last=None, at: datetime | None = None, source="static"):
        bid, ask = D(bid), D(ask)
        self._quotes[symbol.upper()] = Quote(
            symbol=symbol.upper(),
            bid=bid,
            ask=ask,
            last=D(last) if last is not None else (bid + ask) / 2,
            at=at or datetime.now(timezone.utc),
            source=source,
        )

    def quote(self, symbol: str) -> Quote | None:
        return self._quotes.get(symbol.upper())


class SimpleNYSEClock:
    """Regular hours 9:30-16:00 ET, Mon-Fri. Ignores holidays.

    The Alpaca adapter replaces this with the broker's own clock, which
    knows holidays and early closes.
    """

    def is_open(self, now: datetime, extended: bool = False) -> bool:
        local = now.astimezone(NY)
        if local.weekday() >= 5:
            return False
        if extended:
            return time(4, 0) <= local.time() < time(20, 0)
        return time(9, 30) <= local.time() < time(16, 0)


class AlwaysOpenClock:
    def is_open(self, now: datetime, extended: bool = False) -> bool:
        return True
