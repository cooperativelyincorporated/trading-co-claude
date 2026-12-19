"""Database tables.

Money and quantities are stored as exact decimal strings so SQLite (tests)
and Postgres (production) behave the same.
"""

from __future__ import annotations

import enum
from datetime import date, datetime, timezone
from decimal import Decimal

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class DecimalString(TypeDecorator):
    impl = String(40)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return str(Decimal(value))

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return Decimal(value)


class UTCDateTime(TypeDecorator):
    """Always hand back timezone-aware UTC datetimes (SQLite drops tzinfo)."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime")
        return value.astimezone(timezone.utc)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class Base(DeclarativeBase):
    pass


class Mode(str, enum.Enum):
    PAPER_AUTO = "paper_auto"  # Version A: approved proposals run straight away
    ASSISTED = "assisted"  # Version B: owner approves every order
    LIVE_ASSISTED = "live_assisted"  # real money, owner approves every order
    LIVE_AUTO = "live_auto"  # real money, autonomous (double-locked)


LIVE_MODES = {Mode.LIVE_ASSISTED, Mode.LIVE_AUTO}


class ProposalStatus(str, enum.Enum):
    REJECTED = "rejected"  # failed validation or risk
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"  # turned into an order
    DECLINED = "declined"  # owner said no
    EXPIRED = "expired"  # owner didn't answer in time
    HOLD = "hold"  # agent chose to do nothing; recorded for scoring


class OrderStatus(str, enum.Enum):
    NEW = "new"  # created locally, not yet acknowledged by the broker
    SUBMITTED = "submitted"  # broker acknowledged; NOT a fill
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    CANCELED = "canceled"
    REJECTED = "rejected"
    EXPIRED = "expired"
    UNKNOWN = "unknown"  # submit timed out; reconciler must resolve


OPEN_ORDER_STATUSES = {
    OrderStatus.NEW,
    OrderStatus.SUBMITTED,
    OrderStatus.PARTIALLY_FILLED,
    OrderStatus.UNKNOWN,
}


class Agent(Base):
    __tablename__ = "agents"

    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(80))
    key_sha256: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    portfolios: Mapped[list["Portfolio"]] = relationship(back_populates="agent")


class Portfolio(Base):
    __tablename__ = "portfolios"

    id: Mapped[str] = mapped_column(String(60), primary_key=True)
    agent_id: Mapped[str | None] = mapped_column(ForeignKey("agents.id"), nullable=True)
    name: Mapped[str] = mapped_column(String(80))
    broker: Mapped[str] = mapped_column(String(30), default="sim")
    mode: Mapped[Mode] = mapped_column(String(20), default=Mode.PAPER_AUTO)
    starting_cash: Mapped[Decimal] = mapped_column(DecimalString)
    cash: Mapped[Decimal] = mapped_column(DecimalString)
    realized_pnl: Mapped[Decimal] = mapped_column(DecimalString, default=Decimal("0"))
    fees_paid: Mapped[Decimal] = mapped_column(DecimalString, default=Decimal("0"))
    # Risk limits (owner-set).
    max_position_pct: Mapped[Decimal] = mapped_column(DecimalString, default=Decimal("20"))
    max_open_positions: Mapped[int] = mapped_column(Integer, default=8)
    daily_loss_halt_pct: Mapped[Decimal] = mapped_column(DecimalString, default=Decimal("3"))
    min_expected_net_profit: Mapped[Decimal] = mapped_column(DecimalString, default=Decimal("1.00"))
    max_orders_per_minute: Mapped[int] = mapped_column(Integer, default=10)
    min_share_price: Mapped[Decimal] = mapped_column(DecimalString, default=Decimal("1.00"))
    allow_extended_hours: Mapped[bool] = mapped_column(Boolean, default=False)
    symbol_allowlist: Mapped[list | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)

    agent: Mapped[Agent | None] = relationship(back_populates="portfolios")
    positions: Mapped[list["Position"]] = relationship(back_populates="portfolio")


class Position(Base):
    __tablename__ = "positions"
    __table_args__ = (UniqueConstraint("portfolio_id", "symbol"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    portfolio_id: Mapped[str] = mapped_column(ForeignKey("portfolios.id"))
    symbol: Mapped[str] = mapped_column(String(16))
    qty: Mapped[Decimal] = mapped_column(DecimalString)
    avg_cost: Mapped[Decimal] = mapped_column(DecimalString)  # per share, includes buy fees

    portfolio: Mapped[Portfolio] = relationship(back_populates="positions")


class Proposal(Base):
    __tablename__ = "proposals"
    __table_args__ = (UniqueConstraint("agent_id", "idempotency_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"))
    portfolio_id: Mapped[str] = mapped_column(ForeignKey("portfolios.id"))
    idempotency_key: Mapped[str | None] = mapped_column(String(80), nullable=True)
    action: Mapped[str] = mapped_column(String(8))  # BUY / SELL / HOLD
    symbol: Mapped[str | None] = mapped_column(String(16), nullable=True)
    qty: Mapped[Decimal | None] = mapped_column(DecimalString, nullable=True)
    order_type: Mapped[str] = mapped_column(String(10), default="market")
    limit_price: Mapped[Decimal | None] = mapped_column(DecimalString, nullable=True)
    target_price: Mapped[Decimal | None] = mapped_column(DecimalString, nullable=True)
    stop_price: Mapped[Decimal | None] = mapped_column(DecimalString, nullable=True)
    confidence: Mapped[Decimal | None] = mapped_column(DecimalString, nullable=True)
    thesis: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[ProposalStatus] = mapped_column(String(20))
    risk_report: Mapped[dict] = mapped_column(JSON, default=dict)
    quote_snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    owner_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # Sent to the broker. Encodes portfolio so every fill can be attributed.
    client_order_id: Mapped[str] = mapped_column(String(64), unique=True)
    proposal_id: Mapped[int] = mapped_column(ForeignKey("proposals.id"))
    portfolio_id: Mapped[str] = mapped_column(ForeignKey("portfolios.id"))
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id"))
    broker: Mapped[str] = mapped_column(String(30))
    broker_order_id: Mapped[str | None] = mapped_column(String(80), nullable=True)
    symbol: Mapped[str] = mapped_column(String(16))
    side: Mapped[str] = mapped_column(String(4))  # buy / sell
    qty: Mapped[Decimal] = mapped_column(DecimalString)
    filled_qty: Mapped[Decimal] = mapped_column(DecimalString, default=Decimal("0"))
    order_type: Mapped[str] = mapped_column(String(10))
    limit_price: Mapped[Decimal | None] = mapped_column(DecimalString, nullable=True)
    # Trigger price of a protective stop order (order_type "stop").
    stop_trigger: Mapped[Decimal | None] = mapped_column(DecimalString, nullable=True)
    # Cash held back for an open buy (price estimate x remaining qty + fees).
    reserved_cash: Mapped[Decimal] = mapped_column(DecimalString, default=Decimal("0"))
    status: Mapped[OrderStatus] = mapped_column(String(20), default=OrderStatus.NEW)
    status_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class Fill(Base):
    __tablename__ = "fills"
    __table_args__ = (UniqueConstraint("broker", "broker_fill_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"))
    portfolio_id: Mapped[str] = mapped_column(ForeignKey("portfolios.id"))
    broker: Mapped[str] = mapped_column(String(30))
    broker_fill_id: Mapped[str] = mapped_column(String(80))
    symbol: Mapped[str] = mapped_column(String(16))
    side: Mapped[str] = mapped_column(String(4))
    qty: Mapped[Decimal] = mapped_column(DecimalString)
    price: Mapped[Decimal] = mapped_column(DecimalString)
    fees: Mapped[Decimal] = mapped_column(DecimalString, default=Decimal("0"))
    realized_pnl: Mapped[Decimal] = mapped_column(DecimalString, default=Decimal("0"))
    filled_at: Mapped[datetime] = mapped_column(UTCDateTime)


class Halt(Base):
    """An active kill switch. scope: global / broker / agent / portfolio."""

    __tablename__ = "halts"
    __table_args__ = (UniqueConstraint("scope", "target"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scope: Mapped[str] = mapped_column(String(12))
    target: Mapped[str] = mapped_column(String(60), default="*")
    reason: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class DayMark(Base):
    """Equity at the first check of each trading day, for the daily loss halt."""

    __tablename__ = "day_marks"
    __table_args__ = (UniqueConstraint("portfolio_id", "day"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    portfolio_id: Mapped[str] = mapped_column(ForeignKey("portfolios.id"))
    day: Mapped[date] = mapped_column(Date)
    start_equity: Mapped[Decimal] = mapped_column(DecimalString)


class AuditEvent(Base):
    """Append-only log of everything that happened."""

    __tablename__ = "audit_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    actor: Mapped[str] = mapped_column(String(60))  # agent id, "owner" or "system"
    kind: Mapped[str] = mapped_column(String(40))
    portfolio_id: Mapped[str | None] = mapped_column(String(60), nullable=True)
    ref: Mapped[str | None] = mapped_column(String(80), nullable=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
