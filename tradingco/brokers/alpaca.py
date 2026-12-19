"""Alpaca adapter: market data, market clock, and paper/live trading.

Paper and live use the same API with different base URLs and keys. The
adapter refuses to start if the URL and the declared mode disagree, so a
paper adapter can never talk to the live endpoint or the other way round.

Keys are read from the server's environment or a root-only file. They are
never sent to agents, written to the database or logged.
"""

from __future__ import annotations

import time as _time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import httpx

from ..costs import CostModel
from ..marketdata import Quote
from ..models import OrderStatus
from ..money import D
from .base import BrokerError, BrokerFill, BrokerTimeout, OrderRequest, OrderState

PAPER_URL = "https://paper-api.alpaca.markets"
LIVE_URL = "https://api.alpaca.markets"
DATA_URL = "https://data.alpaca.markets"

# Alpaca order status -> our status. Anything not listed is treated as open.
_STATUS = {
    "filled": OrderStatus.FILLED,
    "partially_filled": OrderStatus.PARTIALLY_FILLED,
    "canceled": OrderStatus.CANCELED,
    "expired": OrderStatus.EXPIRED,
    "rejected": OrderStatus.REJECTED,
    "done_for_day": OrderStatus.EXPIRED,
    "replaced": OrderStatus.CANCELED,
}


class AlpacaCredentials:
    def __init__(self, key_id: str, secret: str) -> None:
        if not key_id or not secret:
            raise ValueError("Alpaca key id and secret are required")
        self.key_id = key_id
        self.secret = secret

    def headers(self) -> dict:
        return {"APCA-API-KEY-ID": self.key_id, "APCA-API-SECRET-KEY": self.secret}

    def __repr__(self) -> str:  # never print secrets
        return "AlpacaCredentials(<redacted>)"

    @classmethod
    def from_file(cls, path: str | Path) -> "AlpacaCredentials":
        """Read a key file. Accepts 'KEY=value' lines or two bare lines (id, secret)."""
        text = Path(path).read_text(encoding="utf-8-sig")
        pairs: dict[str, str] = {}
        bare: list[str] = []
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            for sep in ("=", ":"):
                if sep in line:
                    k, v = line.split(sep, 1)
                    pairs[k.strip().upper().replace("-", "_").replace(" ", "_")] = v.strip().strip('"\'')
                    break
            else:
                bare.append(line)
        key = _first(pairs, "APCA_API_KEY_ID", "ALPACA_API_KEY", "ALPACA_KEY_ID", "API_KEY", "KEY_ID", "KEY")
        sec = _first(pairs, "APCA_API_SECRET_KEY", "ALPACA_SECRET_KEY", "ALPACA_API_SECRET",
                     "SECRET_KEY", "API_SECRET", "SECRET")
        if not (key and sec):
            # Labels on their own lines ("Key" then the value on the next line),
            # or two bare lines (id, secret). Label words are never taken as values.
            labels = {"alpaca", "paper", "key", "api key", "key id", "api key id", "secret", "secret key",
                      "api secret", "endpoint"}
            values = [b for b in bare if b.lower().rstrip(":") not in labels and "://" not in b]
            ids = [v for v in values if v.upper().startswith(("PK", "AK", "CK"))]
            if ids:
                key = ids[0]
                after = values[values.index(key) + 1:]
                sec = next((v for v in after if v not in ids), None)
            elif len(values) >= 2:
                key, sec = values[0], values[1]
        return cls(key or "", sec or "")


def _first(d: dict, *names: str) -> str | None:
    for n in names:
        if d.get(n):
            return d[n]
    return None


class _Http:
    def __init__(self, base_url: str, creds: AlpacaCredentials, transport=None, timeout=10.0) -> None:
        self.client = httpx.Client(base_url=base_url, headers=creds.headers(), timeout=timeout,
                                   transport=transport)

    def request(self, method: str, path: str, **kw) -> httpx.Response:
        try:
            return self.client.request(method, path, **kw)
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            raise BrokerTimeout(f"{method} {path}: {type(exc).__name__}") from exc


class AlpacaBroker:
    def __init__(
        self,
        creds: AlpacaCredentials,
        live: bool = False,
        base_url: str | None = None,
        costs: CostModel | None = None,
        transport=None,
        name: str | None = None,
    ) -> None:
        url = base_url or (LIVE_URL if live else PAPER_URL)
        if live and "paper" in url:
            raise ValueError("live adapter pointed at the paper endpoint")
        if not live and url.rstrip("/") != PAPER_URL and transport is None:
            raise ValueError("paper adapter must use the Alpaca paper endpoint")
        self.is_live = live
        self.name = name or ("alpaca_live" if live else "alpaca_paper")
        self.costs = costs or CostModel()
        self.http = _Http(url, creds, transport)

    # -- Broker interface ----------------------------------------------------
    def submit(self, req: OrderRequest) -> OrderState:
        body = {
            "symbol": req.symbol,
            "qty": str(req.qty),
            "side": req.side,
            "type": req.order_type,
            "time_in_force": "day",
            "client_order_id": req.client_order_id,
        }
        if req.order_type == "limit":
            body["limit_price"] = str(req.limit_price)
        if req.order_type == "stop":
            body["stop_price"] = str(req.stop_price)
        r = self.http.request("POST", "/v2/orders", json=body)
        if r.status_code == 422 and "client_order_id" in r.text.lower():
            # Already placed (e.g. a retry after a timeout): fetch it instead.
            existing = self.get_order(req.client_order_id)
            if existing is not None:
                return existing
        if r.status_code >= 500:
            raise BrokerTimeout(f"broker error {r.status_code}; order state unknown")
        if r.status_code >= 400:
            raise BrokerError(_msg(r))
        return self._state(r.json())

    def cancel(self, client_order_id: str) -> None:
        o = self._raw_order(client_order_id)
        if o is None:
            raise BrokerError("unknown order")
        r = self.http.request("DELETE", f"/v2/orders/{o['id']}")
        if r.status_code not in (200, 204, 422):  # 422 = already final
            raise BrokerError(_msg(r))

    def get_order(self, client_order_id: str) -> OrderState | None:
        o = self._raw_order(client_order_id)
        return None if o is None else self._state(o)

    def fills(self, client_order_id: str) -> list[BrokerFill]:
        o = self._raw_order(client_order_id)
        if o is None:
            return []
        out: list[BrokerFill] = []
        token = None
        while True:
            params = {"activity_types": "FILL", "order_id": o["id"], "direction": "asc", "page_size": 100}
            if token:
                params["page_token"] = token
            r = self.http.request("GET", "/v2/account/activities", params=params)
            if r.status_code >= 400:
                raise BrokerTimeout(f"could not read fills: {_msg(r)}")
            page = r.json()
            for a in page:
                if a.get("order_id") != o["id"]:
                    continue
                qty, price = D(a["qty"]), D(a["price"])
                side = a["side"].lower()
                if side.startswith("sell"):
                    side = "sell"
                out.append(BrokerFill(
                    broker_fill_id=str(a["id"]),
                    client_order_id=client_order_id,
                    symbol=a["symbol"],
                    side=side,
                    qty=qty,
                    price=price,
                    # Alpaca is commission-free; regulatory fees apply to sells.
                    fees=self.costs.regulatory_fees(side, qty, price),
                    at=_ts(a["transaction_time"]),
                ))
            if len(page) < 100:
                return out
            token = page[-1]["id"]

    # -- extras ----------------------------------------------------------------
    def account(self) -> dict:
        r = self.http.request("GET", "/v2/account")
        if r.status_code >= 400:
            raise BrokerError(_msg(r))
        a = r.json()
        return {k: a.get(k) for k in ("status", "currency", "cash", "buying_power", "equity",
                                       "trading_blocked", "account_blocked", "pattern_day_trader")}

    def positions(self) -> list[dict]:
        r = self.http.request("GET", "/v2/positions")
        if r.status_code >= 400:
            raise BrokerError(_msg(r))
        return [{k: p.get(k) for k in ("symbol", "qty", "avg_entry_price", "market_value", "unrealized_pl")}
                for p in r.json()]

    def _raw_order(self, client_order_id: str) -> dict | None:
        r = self.http.request("GET", "/v2/orders:by_client_order_id",
                              params={"client_order_id": client_order_id})
        if r.status_code == 404:
            return None
        if r.status_code >= 400:
            raise BrokerTimeout(f"could not read order: {_msg(r)}")
        return r.json()

    @staticmethod
    def _state(o: dict) -> OrderState:
        return OrderState(
            client_order_id=o["client_order_id"],
            broker_order_id=o["id"],
            status=_STATUS.get(o.get("status", ""), OrderStatus.SUBMITTED),
            filled_qty=D(o.get("filled_qty") or "0"),
            detail=o.get("status", ""),
        )


class AlpacaMarketData:
    """Latest quotes from Alpaca's data API, cached briefly.

    feed="iex" works on free plans; "sip" needs a market data subscription.
    """

    def __init__(self, creds: AlpacaCredentials, feed: str = "iex", cache_seconds: float = 2.0,
                 transport=None) -> None:
        self.http = _Http(DATA_URL, creds, transport)
        self.feed = feed
        self.cache_seconds = cache_seconds
        self._cache: dict[str, tuple[float, Quote | None]] = {}

    def quote(self, symbol: str) -> Quote | None:
        symbol = symbol.upper()
        hit = self._cache.get(symbol)
        if hit and _time.monotonic() - hit[0] < self.cache_seconds:
            return hit[1]
        q = None
        try:
            r = self.http.request("GET", f"/v2/stocks/{symbol}/quotes/latest", params={"feed": self.feed})
            if r.status_code == 200:
                data = r.json().get("quote") or {}
                bid, ask = D(data.get("bp") or 0), D(data.get("ap") or 0)
                if data.get("t") and (bid > 0 or ask > 0):
                    q = Quote(symbol=symbol, bid=bid, ask=ask,
                              last=(bid + ask) / 2 if bid > 0 and ask > 0 else max(bid, ask),
                              at=_ts(data["t"]), source=f"alpaca-{self.feed}")
        except BrokerTimeout:
            q = None  # fail closed: no quote means no entry
        self._cache[symbol] = (_time.monotonic(), q)
        return q

    def bars(self, symbol: str, timeframe: str = "5Min", limit: int = 120) -> list[dict]:
        """Recent bars, oldest first. Empty list on any problem (fail closed)."""
        try:
            return _bars_impl(self, symbol, timeframe, limit)
        except BrokerTimeout:
            return []


def _bars_impl(md: "AlpacaMarketData", symbol: str, timeframe: str = "5Min", limit: int = 120) -> list[dict]:
    from datetime import timedelta
    start = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    out: list[dict] = []
    token = None
    for _ in range(10):
        params = {"timeframe": timeframe, "start": start, "limit": 1000, "feed": md.feed, "adjustment": "split"}
        if token:
            params["page_token"] = token
        r = md.http.request("GET", f"/v2/stocks/{symbol.upper()}/bars", params=params)
        if r.status_code != 200:
            return []
        data = r.json()
        out.extend(data.get("bars") or [])
        token = data.get("next_page_token")
        if not token:
            break
    return [{"t": _ts(b["t"]), "o": D(b["o"]), "h": D(b["h"]), "l": D(b["l"]), "c": D(b["c"]), "v": b.get("v", 0)}
            for b in out[-limit:]]


class AlpacaClock:
    """Uses the broker's clock (knows holidays and early closes). Fails closed."""

    def __init__(self, creds: AlpacaCredentials, base_url: str = PAPER_URL, cache_seconds: float = 30,
                 transport=None) -> None:
        self.http = _Http(base_url, creds, transport)
        self.cache_seconds = cache_seconds
        self._cached: tuple[float, bool] | None = None
        self._next_close: datetime | None = None

    def is_open(self, now: datetime, extended: bool = False) -> bool:
        if extended:
            return False  # extended hours not supported in this build
        if self._cached and _time.monotonic() - self._cached[0] < self.cache_seconds:
            return self._cached[1]
        self._refresh()
        return self._cached[1]

    def minutes_to_close(self, now: datetime) -> float | None:
        """Minutes until today's close (handles early closes). None if unknown."""
        self.is_open(now)
        if self._next_close is None:
            return None
        return (self._next_close - now).total_seconds() / 60

    def _refresh(self) -> None:
        self._next_close = getattr(self, "_next_close", None)
        try:
            r = self.http.request("GET", "/v2/clock")
            data = r.json() if r.status_code == 200 else {}
            is_open = bool(data.get("is_open"))
            self._next_close = _ts(data["next_close"]) if data.get("next_close") else None
        except (BrokerTimeout, ValueError):
            is_open = False
        self._cached = (_time.monotonic(), is_open)


def _msg(r: httpx.Response) -> str:
    try:
        return f"{r.status_code}: {r.json().get('message', r.text)[:300]}"
    except Exception:
        return f"{r.status_code}: {r.text[:300]}"


def _ts(s: str) -> datetime:
    s = s.replace("Z", "+00:00")
    # Alpaca sends nanoseconds; Python handles at most microseconds.
    if "." in s:
        head, rest = s.split(".", 1)
        frac = "".join(ch for ch in rest if ch.isdigit())
        tz = rest[len(frac):]
        s = f"{head}.{frac[:6]}{tz}"
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


__all__ = ["AlpacaBroker", "AlpacaClock", "AlpacaCredentials", "AlpacaMarketData", "Decimal"]
