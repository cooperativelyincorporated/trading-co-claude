"""Alpaca adapter against a fake Alpaca server (no network, no real keys)."""

from __future__ import annotations

import json
from datetime import timezone
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from conftest import OPEN_TIME, FakeNow
from tradingco.brokers.alpaca import AlpacaBroker, AlpacaClock, AlpacaCredentials, AlpacaMarketData, _ts
from tradingco.brokers.base import BrokerError, OrderRequest
from tradingco.config import Settings
from tradingco.core import ProposalIn, TradingCore
from tradingco.marketdata import AlwaysOpenClock, StaticMarketData
from tradingco.models import OrderStatus

CREDS = AlpacaCredentials("PKTEST", "secret")


class FakeAlpaca:
    """Just enough of Alpaca's trading API to exercise the adapter."""

    def __init__(self) -> None:
        self.orders: dict[str, dict] = {}  # by client_order_id
        self.activities: list[dict] = []
        self.fail_next_post: int | None = None
        self.seen_headers: list[dict] = []
        self.partial = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.seen_headers.append(dict(request.headers))
        path = request.url.path
        if request.method == "POST" and path == "/v2/orders":
            if self.fail_next_post:
                code, self.fail_next_post = self.fail_next_post, None
                return httpx.Response(code, json={"message": "nope"})
            body = json.loads(request.content)
            cid = body["client_order_id"]
            if cid in self.orders:
                return httpx.Response(422, json={"message": "client_order_id must be unique"})
            oid = f"uuid-{len(self.orders) + 1}"
            qty = Decimal(body["qty"])
            fill_qty = qty if not self.partial else qty - 1
            o = {"id": oid, "client_order_id": cid, "symbol": body["symbol"], "qty": body["qty"],
                 "status": "filled" if fill_qty == qty else "partially_filled", "filled_qty": str(fill_qty)}
            self.orders[cid] = o
            self.activities.append({
                "id": f"20261215160000000::{oid}-1", "activity_type": "FILL", "order_id": oid,
                "symbol": body["symbol"], "side": body["side"], "qty": str(fill_qty), "price": "200.03",
                "transaction_time": "2026-12-15T16:00:00.123456789Z",
                "type": "fill" if fill_qty == qty else "partial_fill"})
            return httpx.Response(200, json=o)
        if request.method == "GET" and path == "/v2/orders:by_client_order_id":
            o = self.orders.get(request.url.params["client_order_id"])
            return httpx.Response(200, json=o) if o else httpx.Response(404, json={"message": "not found"})
        if request.method == "DELETE" and path.startswith("/v2/orders/"):
            oid = path.rsplit("/", 1)[1]
            for o in self.orders.values():
                if o["id"] == oid:
                    o["status"] = "canceled"
            return httpx.Response(204)
        if request.method == "GET" and path == "/v2/account/activities":
            oid = request.url.params.get("order_id")
            return httpx.Response(200, json=[a for a in self.activities if a["order_id"] == oid])
        if request.method == "GET" and path == "/v2/clock":
            return httpx.Response(200, json={"is_open": True, "next_close": "2026-12-15T16:00:00-05:00"})
        if request.method == "GET" and path == "/v2/stocks/AAPL/quotes/latest":
            return httpx.Response(200, json={"symbol": "AAPL", "quote": {
                "t": "2026-12-15T16:00:00.5Z", "bp": 199.98, "ap": 200.02, "bs": 1, "as": 1}})
        if request.method == "GET" and path.startswith("/v2/stocks/"):
            return httpx.Response(404, json={"message": "no quote"})
        return httpx.Response(404, json={"message": f"unhandled {request.method} {path}"})


@pytest.fixture
def fake():
    return FakeAlpaca()


@pytest.fixture
def broker(fake):
    return AlpacaBroker(CREDS, transport=httpx.MockTransport(fake.handler))


def req(cid="tc-1-p", qty="5"):
    return OrderRequest(client_order_id=cid, symbol="AAPL", side="buy", qty=Decimal(qty), order_type="market")


def test_submit_and_read_fills(broker, fake):
    st = broker.submit(req())
    assert st.status == OrderStatus.FILLED and st.broker_order_id == "uuid-1"
    fills = broker.fills("tc-1-p")
    assert len(fills) == 1 and fills[0].qty == 5 and fills[0].price == Decimal("200.03")
    assert fills[0].at.tzinfo == timezone.utc
    assert fake.seen_headers[0]["apca-api-key-id"] == "PKTEST"


def test_duplicate_client_id_returns_existing(broker):
    broker.submit(req())
    st = broker.submit(req())  # retry after a timeout
    assert st.broker_order_id == "uuid-1"


def test_rejection_and_server_error(broker, fake):
    fake.fail_next_post = 403
    with pytest.raises(BrokerError):
        broker.submit(req("a"))
    fake.fail_next_post = 503
    from tradingco.brokers.base import BrokerTimeout
    with pytest.raises(BrokerTimeout):  # 5xx: the order may or may not exist
        broker.submit(req("b"))


def test_unknown_order(broker):
    assert broker.get_order("nope") is None
    assert broker.fills("nope") == []


def test_paper_adapter_cannot_point_at_live():
    with pytest.raises(ValueError):
        AlpacaBroker(CREDS, live=False, base_url="https://api.alpaca.markets")
    with pytest.raises(ValueError):
        AlpacaBroker(CREDS, live=True, base_url="https://paper-api.alpaca.markets")
    assert AlpacaBroker(CREDS).is_live is False


def test_market_data_and_clock(fake):
    md = AlpacaMarketData(CREDS, transport=httpx.MockTransport(fake.handler))
    q = md.quote("aapl")
    assert q.bid == Decimal("199.98") and q.ask == Decimal("200.02") and q.source == "alpaca-iex"
    assert md.quote("ZZZZ") is None
    clock = AlpacaClock(CREDS, transport=httpx.MockTransport(fake.handler))
    assert clock.is_open(OPEN_TIME)
    assert clock.minutes_to_close(OPEN_TIME) == 300  # 11:00 -> 16:00 ET


def test_clock_fails_closed():
    def boom(request):
        raise httpx.ConnectError("down")
    assert AlpacaClock(CREDS, transport=httpx.MockTransport(boom)).is_open(OPEN_TIME) is False


def test_credentials_file_formats(tmp_path):
    p = tmp_path / "a.txt"
    p.write_text("APCA_API_KEY_ID=PK1\nAPCA_API_SECRET_KEY=s1\n")
    assert AlpacaCredentials.from_file(p).key_id == "PK1"
    p.write_text("API Key: PK2\nSecret Key: s2\n")
    c = AlpacaCredentials.from_file(p)
    assert (c.key_id, c.secret) == ("PK2", "s2")
    p.write_text("PK3\ns3\n")
    assert AlpacaCredentials.from_file(p).secret == "s3"
    assert "s3" not in repr(AlpacaCredentials.from_file(p))
    p.write_text("Alpaca\nKey\nPK4XYZ\nSecret\nsecret4\nhttps://paper-api.alpaca.markets\n")
    c = AlpacaCredentials.from_file(p)
    assert (c.key_id, c.secret) == ("PK4XYZ", "secret4")


def test_nanosecond_timestamps():
    assert _ts("2026-12-15T16:00:00.123456789Z").microsecond == 123456
    assert _ts("2026-12-15T16:00:00Z").tzinfo is not None


def test_end_to_end_with_core(fake):
    now = FakeNow(OPEN_TIME)
    market = StaticMarketData()
    market.set("AAPL", "199.98", "200.02", at=now())
    broker = AlpacaBroker(CREDS, transport=httpx.MockTransport(fake.handler))
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    core = TradingCore(Settings(), market, {"alpaca_paper": broker}, clock=AlwaysOpenClock(), now=now,
                       engine=engine)
    core.create_agent("claude", "Claude")
    core.create_portfolio("claude-alpaca", "claude", "3000", broker="alpaca_paper",
                          max_position_pct=Decimal("50"))
    fake.partial = True
    core.submit_proposal("claude", ProposalIn(portfolio_id="claude-alpaca", action="BUY", symbol="AAPL",
                                              qty=Decimal("5"), target_price=Decimal("215")))
    order = core.orders_for("claude-alpaca")[0]
    assert order.status == OrderStatus.PARTIALLY_FILLED and order.filled_qty == 4
    assert order.client_order_id in fake.orders  # attributable at the broker
    core.reconcile()
    assert len(core.fills_for("claude-alpaca")) == 1  # no double counting
