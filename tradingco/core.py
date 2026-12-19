"""The trading core: proposals, modes, orders, fills and the ledger.

Flow:  agent proposal -> risk engine -> mode router
         paper_auto / live_auto  -> order placed now
         assisted / live_assisted -> waits for the owner's approval
       order -> broker -> confirmed fills -> ledger (cash, positions, P&L)

Only broker-confirmed fills move cash or positions. "Submitted" is never a fill.
"""

from __future__ import annotations

import functools
import hashlib
import logging
import secrets
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Callable

from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session, sessionmaker

from .brokers.base import Broker, BrokerError, BrokerFill, BrokerTimeout, OrderRequest
from .config import Settings
from .costs import CostModel
from .marketdata import NY, MarketClock, MarketData, SimpleNYSEClock
from .models import (
    LIVE_MODES,
    OPEN_ORDER_STATUSES,
    Agent,
    AuditEvent,
    Base,
    DayMark,
    Fill,
    Halt,
    Mode,
    Order,
    OrderStatus,
    Portfolio,
    Position,
    Proposal,
    ProposalStatus,
)
from .money import ZERO, D, cents
from .risk import RiskDecision, RiskInput, RiskLimits, evaluate

TERMINAL_ORDER = {OrderStatus.FILLED, OrderStatus.CANCELED, OrderStatus.REJECTED, OrderStatus.EXPIRED}
HALT_SCOPES = {"global", "broker", "agent", "portfolio"}


def _serialized(fn):
    """Run ledger-changing operations one at a time within this process."""

    @functools.wraps(fn)
    def wrapper(self, *a, **kw):
        with self._lock:
            return fn(self, *a, **kw)

    return wrapper


def make_engine(url: str):
    if url.startswith("sqlite"):
        engine = create_engine(url, future=True, connect_args={"check_same_thread": False, "timeout": 30})

        @event.listens_for(engine, "connect")
        def _pragmas(conn, _):
            cur = conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=FULL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        return engine
    return create_engine(url, future=True, pool_pre_ping=True)


log = logging.getLogger("tradingco.core")

class TradingError(Exception):
    """A request that can't be carried out (bad input, wrong owner, locked)."""


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def new_key(prefix: str = "tca") -> str:
    return f"{prefix}_{secrets.token_urlsafe(32)}"


@dataclass
class ProposalIn:
    portfolio_id: str
    action: str  # BUY / SELL / HOLD
    symbol: str | None = None
    qty: Decimal | None = None
    order_type: str = "market"
    limit_price: Decimal | None = None
    target_price: Decimal | None = None
    stop_price: Decimal | None = None
    confidence: Decimal | None = None
    thesis: str = ""
    idempotency_key: str | None = None


class TradingCore:
    def __init__(
        self,
        settings: Settings,
        market: MarketData,
        brokers: dict[str, Broker],
        clock: MarketClock | None = None,
        costs: CostModel | None = None,
        now: Callable[[], datetime] | None = None,
        engine=None,
    ) -> None:
        self.settings = settings
        self.market = market
        self.brokers = brokers
        self.clock = clock or SimpleNYSEClock()
        self.costs = costs or CostModel()
        self.now = now or (lambda: datetime.now(timezone.utc))
        self._lock = threading.RLock()
        self.engine = engine or make_engine(settings.database_url)
        Base.metadata.create_all(self.engine)
        _add_missing_columns(self.engine)
        self.Session = sessionmaker(self.engine, expire_on_commit=False, future=True)

    # ------------------------------------------------------------------ setup
    def create_agent(self, agent_id: str, display_name: str) -> str:
        """Create an agent and return its key. The key is shown only once."""
        key = new_key()
        with self.Session.begin() as s:
            if s.get(Agent, agent_id):
                raise TradingError(f"agent {agent_id} already exists")
            s.add(Agent(id=agent_id, display_name=display_name, key_sha256=hash_key(key)))
            self._audit(s, "owner", "agent_created", ref=agent_id)
        return key

    def rotate_agent_key(self, agent_id: str) -> str:
        key = new_key()
        with self.Session.begin() as s:
            a = self._agent(s, agent_id)
            a.key_sha256 = hash_key(key)
            self._audit(s, "owner", "agent_key_rotated", ref=agent_id)
        return key

    def set_agent_active(self, agent_id: str, active: bool) -> None:
        with self.Session.begin() as s:
            self._agent(s, agent_id).active = active
            self._audit(s, "owner", "agent_active_changed", ref=agent_id, data={"active": active})

    def authenticate(self, key: str) -> Agent | None:
        if not key:
            return None
        with self.Session() as s:
            a = s.scalar(select(Agent).where(Agent.key_sha256 == hash_key(key)))
            return a if a and a.active else None

    def create_portfolio(
        self,
        portfolio_id: str,
        agent_id: str | None,
        starting_cash,
        name: str | None = None,
        broker: str = "sim",
        mode: Mode = Mode.PAPER_AUTO,
        **limits,
    ) -> None:
        mode = Mode(mode)
        self._check_mode_broker(mode, broker)
        cash = D(starting_cash)
        if cash <= 0:
            raise TradingError("starting cash must be positive")
        with self.Session.begin() as s:
            if s.get(Portfolio, portfolio_id):
                raise TradingError(f"portfolio {portfolio_id} already exists")
            if agent_id:
                self._agent(s, agent_id)
            p = Portfolio(
                id=portfolio_id,
                agent_id=agent_id,
                name=name or portfolio_id,
                broker=broker,
                mode=mode.value,
                starting_cash=cash,
                cash=cash,
                realized_pnl=ZERO,
                fees_paid=ZERO,
            )
            for k, v in limits.items():
                if not hasattr(Portfolio, k):
                    raise TradingError(f"unknown limit {k}")
                setattr(p, k, v)
            s.add(p)
            self._audit(s, "owner", "portfolio_created", portfolio_id=portfolio_id,
                        data={"agent": agent_id, "cash": str(cash), "broker": broker, "mode": mode.value})

    def set_mode(self, portfolio_id: str, mode: Mode) -> None:
        mode = Mode(mode)
        with self.Session.begin() as s:
            p = self._portfolio(s, portfolio_id)
            self._check_mode_broker(mode, p.broker)
            old = p.mode
            p.mode = mode.value
            self._audit(s, "owner", "mode_changed", portfolio_id=portfolio_id,
                        data={"from": str(old), "to": mode.value})

    def _check_mode_broker(self, mode: Mode, broker_name: str) -> None:
        broker = self.brokers.get(broker_name)
        if broker is None:
            raise TradingError(f"unknown broker {broker_name}")
        if mode in LIVE_MODES and not broker.is_live:
            raise TradingError("live modes need a live broker")
        if mode not in LIVE_MODES and broker.is_live:
            raise TradingError("a live broker can only be used in a live mode")
        if mode in LIVE_MODES and not self.settings.live_unlocked:
            raise TradingError("live trading is locked on this server")
        if mode == Mode.LIVE_AUTO and not self.settings.live_auto_unlocked:
            raise TradingError("live autonomous trading is locked on this server")

    # ------------------------------------------------------------------ halts
    def halt(self, scope: str, target: str = "*", reason: str = "", actor: str = "owner") -> None:
        if scope not in HALT_SCOPES:
            raise TradingError(f"scope must be one of {sorted(HALT_SCOPES)}")
        with self.Session.begin() as s:
            existing = s.scalar(select(Halt).where(Halt.scope == scope, Halt.target == target))
            if existing is None:
                s.add(Halt(scope=scope, target=target, reason=reason))
            self._audit(s, actor, "halt_on", data={"scope": scope, "target": target, "reason": reason})

    def resume(self, scope: str, target: str = "*", actor: str = "owner") -> None:
        with self.Session.begin() as s:
            h = s.scalar(select(Halt).where(Halt.scope == scope, Halt.target == target))
            if h:
                s.delete(h)
            self._audit(s, actor, "halt_off", data={"scope": scope, "target": target})

    def list_halts(self) -> list[dict]:
        with self.Session() as s:
            return [
                {"scope": h.scope, "target": h.target, "reason": h.reason, "since": h.created_at.isoformat()}
                for h in s.scalars(select(Halt))
            ]

    def _active_halts(self, s: Session, p: Portfolio, agent_id: str) -> tuple[str, ...]:
        wanted = {("global", "*"), ("broker", p.broker), ("agent", agent_id), ("portfolio", p.id)}
        out = []
        for h in s.scalars(select(Halt)):
            if (h.scope, h.target) in wanted:
                out.append(f"{h.scope} halt{'' if h.target == '*' else ' on ' + h.target}"
                           f"{': ' + h.reason if h.reason else ''}")
        return tuple(out)

    # -------------------------------------------------------------- proposals
    @_serialized
    def submit_proposal(self, agent_id: str, pin: ProposalIn) -> Proposal:
        action = (pin.action or "").upper()
        if action not in {"BUY", "SELL", "HOLD"}:
            raise TradingError("action must be BUY, SELL or HOLD")
        if action == "SELL" and pin.symbol:
            # A protective stop holds the shares at the broker; lift it so this sell can go.
            self.cancel_protective_stops(pin.portfolio_id, pin.symbol.upper().strip())
        with self.Session.begin() as s:
            agent = self._agent(s, agent_id)
            if not agent.active:
                raise TradingError("agent is disabled")
            p = self._portfolio(s, pin.portfolio_id)
            if p.agent_id != agent_id:
                raise TradingError("that portfolio belongs to another agent")
            if pin.idempotency_key:
                prior = s.scalar(select(Proposal).where(
                    Proposal.agent_id == agent_id, Proposal.idempotency_key == pin.idempotency_key))
                if prior is not None:
                    if prior.status not in (ProposalStatus.REJECTED, ProposalStatus.EXPIRED,
                                            ProposalStatus.DECLINED):
                        return prior
                    # A refused attempt doesn't block a fresh, re-checked one.
                    prior.idempotency_key = f"{pin.idempotency_key[:60]}#retired-{prior.id}"
                    s.flush()

            symbol = (pin.symbol or "").upper().strip() or None
            prop = Proposal(
                agent_id=agent_id,
                portfolio_id=p.id,
                idempotency_key=pin.idempotency_key,
                action=action,
                symbol=symbol,
                qty=D(pin.qty) if pin.qty is not None else None,
                order_type=(pin.order_type or "market").lower(),
                limit_price=_opt(pin.limit_price),
                target_price=_opt(pin.target_price),
                stop_price=_opt(pin.stop_price),
                confidence=_opt(pin.confidence),
                thesis=(pin.thesis or "")[:4000],
                status=ProposalStatus.REJECTED.value,
                risk_report={},
                created_at=self.now(),
            )
            s.add(prop)

            if action == "HOLD":
                prop.status = ProposalStatus.HOLD.value
                s.flush()
                self._audit(s, agent_id, "proposal_hold", portfolio_id=p.id, ref=str(prop.id))
                return prop

            if not symbol or prop.qty is None:
                prop.risk_report = _fail("input", "symbol and qty are required")
                s.flush()
                self._audit(s, agent_id, "proposal_rejected", portfolio_id=p.id, ref=str(prop.id),
                            data=prop.risk_report)
                return prop

            mode = Mode(p.mode)
            try:
                self._check_mode_broker(mode, p.broker)
            except TradingError as exc:
                prop.risk_report = _fail("mode_allowed", str(exc))
                s.flush()
                self._audit(s, agent_id, "proposal_rejected", portfolio_id=p.id, ref=str(prop.id),
                            data=prop.risk_report)
                return prop

            decision, quote = self._risk(s, p, prop)
            prop.risk_report = decision.report()
            prop.quote_snapshot = quote.snapshot() if quote else None
            s.flush()
            if not decision.approved:
                self._audit(s, agent_id, "proposal_rejected", portfolio_id=p.id, ref=str(prop.id),
                            data=prop.risk_report)
                return prop

            if mode in (Mode.ASSISTED, Mode.LIVE_ASSISTED):
                prop.status = ProposalStatus.PENDING_APPROVAL.value
                self._audit(s, agent_id, "proposal_pending", portfolio_id=p.id, ref=str(prop.id))
                return prop

            prop.status = ProposalStatus.APPROVED.value
            prop.decided_at = self.now()
            order = self._create_order(s, p, prop, decision)
            self._audit(s, agent_id, "proposal_auto_approved", portfolio_id=p.id, ref=str(prop.id))
            order_id = order.id
        # The order is committed as NEW before the broker sees it, so a crash
        # after this point can always be reconciled by client_order_id.
        self._send_order(order_id)
        with self.Session() as s:
            return s.get(Proposal, prop.id)

    @_serialized
    def approve(self, proposal_id: int, qty: Decimal | None = None, note: str = "") -> Proposal:
        """Owner approves an assisted proposal. Risk is re-checked with a fresh quote."""
        with self.Session.begin() as s:
            prop = self._proposal(s, proposal_id)
            if prop.status != ProposalStatus.PENDING_APPROVAL:
                raise TradingError(f"proposal is {prop.status}, not pending approval")
            if self._expired(prop):
                prop.status = ProposalStatus.EXPIRED.value
                prop.decided_at = self.now()
                self._audit(s, "system", "proposal_expired", portfolio_id=prop.portfolio_id, ref=str(prop.id))
                return prop
            if qty is not None:
                qty = D(qty)
                if qty <= 0 or qty > prop.qty:
                    raise TradingError("you can only reduce the size, not increase it")
                prop.qty = qty
            p = self._portfolio(s, prop.portfolio_id)
            try:
                self._check_mode_broker(Mode(p.mode), p.broker)
            except TradingError as exc:
                raise TradingError(f"can't approve: {exc}") from exc
            decision, quote = self._risk(s, p, prop)
            prop.risk_report = decision.report()
            prop.quote_snapshot = quote.snapshot() if quote else None
            prop.owner_note = note or None
            if not decision.approved:
                prop.status = ProposalStatus.REJECTED.value
                prop.decided_at = self.now()
                self._audit(s, "owner", "approval_failed_risk", portfolio_id=p.id, ref=str(prop.id),
                            data=prop.risk_report)
                return prop
            prop.status = ProposalStatus.APPROVED.value
            prop.decided_at = self.now()
            order = self._create_order(s, p, prop, decision)
            self._audit(s, "owner", "proposal_approved", portfolio_id=p.id, ref=str(prop.id),
                        data={"qty": str(prop.qty), "note": note})
            order_id = order.id
        self._send_order(order_id)
        with self.Session() as s:
            return s.get(Proposal, proposal_id)

    @_serialized
    def decline(self, proposal_id: int, note: str = "") -> Proposal:
        with self.Session.begin() as s:
            prop = self._proposal(s, proposal_id)
            if prop.status != ProposalStatus.PENDING_APPROVAL:
                raise TradingError(f"proposal is {prop.status}, not pending approval")
            prop.status = ProposalStatus.DECLINED.value
            prop.owner_note = note or None
            prop.decided_at = self.now()
            self._audit(s, "owner", "proposal_declined", portfolio_id=prop.portfolio_id, ref=str(prop.id))
            return prop

    @_serialized
    def expire_stale(self) -> int:
        n = 0
        with self.Session.begin() as s:
            for prop in s.scalars(select(Proposal).where(
                    Proposal.status == ProposalStatus.PENDING_APPROVAL.value)):
                if self._expired(prop):
                    prop.status = ProposalStatus.EXPIRED.value
                    prop.decided_at = self.now()
                    self._audit(s, "system", "proposal_expired", portfolio_id=prop.portfolio_id,
                                ref=str(prop.id))
                    n += 1
        return n

    def pending_approvals(self) -> list[Proposal]:
        with self.Session() as s:
            return list(s.scalars(select(Proposal).where(
                Proposal.status == ProposalStatus.PENDING_APPROVAL.value).order_by(Proposal.id)))

    def _expired(self, prop: Proposal) -> bool:
        return self.now() - prop.created_at > timedelta(seconds=self.settings.approval_ttl_seconds)

    # ------------------------------------------------------------------- risk
    def _risk(self, s: Session, p: Portfolio, prop: Proposal):
        quote = self.market.quote(prop.symbol)
        now = self.now()
        cash_avail = p.cash - self._reserved_cash(s, p.id)
        equity = self._equity(s, p)
        pos = s.scalar(select(Position).where(Position.portfolio_id == p.id, Position.symbol == prop.symbol))
        pos_qty = pos.qty if pos else ZERO
        pos_value = self._mark(pos) if pos else ZERO
        sellable = pos_qty - self._reserved_sell_qty(s, p.id, prop.symbol)
        open_syms = {x.symbol for x in s.scalars(select(Position).where(Position.portfolio_id == p.id))}
        open_syms |= {o.symbol for o in self._open_orders(s, p.id) if o.side == "buy"}
        since = now - timedelta(seconds=60)
        recent = s.scalar(select(func.count(Order.id)).where(
            Order.portfolio_id == p.id, Order.created_at >= since)) or 0
        limits = RiskLimits(
            max_position_pct=p.max_position_pct,
            max_open_positions=p.max_open_positions,
            daily_loss_halt_pct=p.daily_loss_halt_pct,
            min_expected_net_profit=p.min_expected_net_profit,
            max_orders_per_minute=p.max_orders_per_minute,
            min_share_price=p.min_share_price,
            allow_extended_hours=p.allow_extended_hours,
            symbol_allowlist=tuple(x.upper() for x in p.symbol_allowlist) if p.symbol_allowlist else None,
            max_quote_age_seconds=self.settings.max_quote_age_seconds,
        )
        inp = RiskInput(
            action=prop.action,
            symbol=prop.symbol,
            qty=prop.qty,
            order_type=prop.order_type,
            limit_price=prop.limit_price,
            target_price=prop.target_price,
            stop_price=prop.stop_price,
            quote=quote,
            now=now,
            limits=limits,
            cash_available=cash_avail,
            equity=equity,
            day_start_equity=self._day_start_equity(s, p, equity),
            position_qty=pos_qty,
            position_value=pos_value,
            sellable_qty=sellable,
            open_symbols=frozenset(open_syms),
            orders_last_minute=recent,
            halts=self._active_halts(s, p, prop.agent_id),
        )
        return evaluate(inp, self.clock, self.costs), quote

    # ----------------------------------------------------------------- orders
    def _create_order(self, s: Session, p: Portfolio, prop: Proposal, decision: RiskDecision) -> Order:
        side = "buy" if prop.action == "BUY" else "sell"
        order = Order(
            client_order_id="pending",
            proposal_id=prop.id,
            portfolio_id=p.id,
            agent_id=prop.agent_id,
            broker=p.broker,
            symbol=prop.symbol,
            side=side,
            qty=prop.qty,
            filled_qty=ZERO,
            order_type=prop.order_type,
            limit_price=prop.limit_price,
            reserved_cash=decision.estimated_cost if side == "buy" else ZERO,
            status=OrderStatus.NEW.value,
            created_at=self.now(),
            updated_at=self.now(),
        )
        s.add(order)
        s.flush()
        order.client_order_id = f"tc-{order.id}-{p.id}"[:64]
        self._audit(s, prop.agent_id, "order_created", portfolio_id=p.id, ref=order.client_order_id,
                    data={"side": side, "symbol": prop.symbol, "qty": str(prop.qty)})
        return order

    def _send_order(self, order_id: int) -> None:
        with self.Session() as s:
            order = s.get(Order, order_id)
            req = OrderRequest(
                client_order_id=order.client_order_id,
                symbol=order.symbol,
                side=order.side,
                qty=order.qty,
                order_type=order.order_type,
                limit_price=order.limit_price,
                stop_price=order.stop_trigger,
            )
            broker = self.brokers[order.broker]
        try:
            state = broker.submit(req)
        except BrokerTimeout as exc:
            with self.Session.begin() as s:
                o = s.get(Order, order_id)
                o.status = OrderStatus.UNKNOWN.value
                o.status_detail = str(exc)
                o.updated_at = self.now()
                self._audit(s, "system", "order_submit_timeout", portfolio_id=o.portfolio_id,
                            ref=o.client_order_id, data={"error": str(exc)})
            return
        except BrokerError as exc:
            with self.Session.begin() as s:
                o = s.get(Order, order_id)
                self._finish(o, OrderStatus.REJECTED, str(exc))
                self._audit(s, "system", "order_rejected_by_broker", portfolio_id=o.portfolio_id,
                            ref=o.client_order_id, data={"error": str(exc)})
            return
        with self.Session.begin() as s:
            o = s.get(Order, order_id)
            o.broker_order_id = state.broker_order_id
            if o.status == OrderStatus.NEW:
                o.status = OrderStatus.SUBMITTED.value
            self._audit(s, "system", "order_submitted", portfolio_id=o.portfolio_id,
                        ref=o.client_order_id, data={"broker_order_id": state.broker_order_id})
        self._sync_order(order_id)

    # ------------------------------------------------------- protective stops
    def protective_stops(self, portfolio_id: str, symbol: str | None = None) -> list[Order]:
        with self.Session() as s:
            return [o for o in self._open_orders(s, portfolio_id)
                    if o.order_type == "stop" and o.side == "sell" and (symbol is None or o.symbol == symbol)]

    @_serialized
    def place_protective_stop(self, portfolio_id: str, symbol: str, qty, trigger, note: str = "") -> Order:
        """Rest a stop-loss sell at the broker for shares the portfolio holds.

        It only ever reduces risk, so it skips the entry checks, but it can't
        sell more than is held and not already promised to another sell.
        """
        qty, trigger = D(qty), cents(D(trigger))
        with self.Session.begin() as s:
            p = self._portfolio(s, portfolio_id)
            pos = s.scalar(select(Position).where(Position.portfolio_id == p.id, Position.symbol == symbol))
            sellable = (pos.qty if pos else ZERO) - self._reserved_sell_qty(s, p.id, symbol)
            if qty <= 0 or qty > sellable:
                raise TradingError(f"can't protect {qty} {symbol}: {sellable} sellable")
            if trigger <= 0:
                raise TradingError("stop price must be positive")
            prop = Proposal(agent_id=p.agent_id, portfolio_id=p.id, action="SELL", symbol=symbol, qty=qty,
                            order_type="stop", stop_price=trigger, thesis=(note or "protective stop")[:4000],
                            status=ProposalStatus.APPROVED.value, risk_report={"protective_stop": True},
                            created_at=self.now())
            s.add(prop)
            s.flush()
            order = Order(client_order_id="pending", proposal_id=prop.id, portfolio_id=p.id, agent_id=p.agent_id,
                          broker=p.broker, symbol=symbol, side="sell", qty=qty, filled_qty=ZERO,
                          order_type="stop", stop_trigger=trigger, reserved_cash=ZERO,
                          status=OrderStatus.NEW.value, created_at=self.now(), updated_at=self.now())
            s.add(order)
            s.flush()
            order.client_order_id = f"tc-{order.id}-{p.id}"[:64]
            self._audit(s, p.agent_id, "protective_stop_placed", portfolio_id=p.id, ref=order.client_order_id,
                        data={"symbol": symbol, "qty": str(qty), "stop": str(trigger), "note": note})
            oid = order.id
        self._send_order(oid)
        with self.Session() as s:
            return s.get(Order, oid)

    @_serialized
    def restore_simulator_orders(self) -> int:
        """The simulator keeps resting orders in memory only. After a restart,
        hand it back every open, unfilled order so stops keep working."""
        from .brokers.simulator import SimulatorBroker

        sim_names = {n for n, b in self.brokers.items() if isinstance(b, SimulatorBroker)}
        with self.Session() as s:
            ids = [o.id for o in s.scalars(select(Order).where(
                Order.broker.in_(sim_names), Order.status.in_([x.value for x in OPEN_ORDER_STATUSES])))
                if o.filled_qty == 0 and self.brokers[o.broker].get_order(o.client_order_id) is None]
        for oid in ids:
            self._send_order(oid)
        if ids:
            with self.Session.begin() as s:
                self._audit(s, "system", "simulator_orders_restored", data={"order_ids": ids})
        return len(ids)

    @_serialized
    def cancel_protective_stops(self, portfolio_id: str, symbol: str | None = None) -> int:
        n = 0
        for o in self.protective_stops(portfolio_id, symbol):
            try:
                self.cancel_order("owner", o.id)
                n += 1
            except TradingError as exc:
                log.warning("could not cancel protective stop %s: %s", o.client_order_id, exc)
        return n

    @_serialized
    def cancel_order(self, actor: str, order_id: int) -> Order:
        with self.Session() as s:
            o = s.get(Order, order_id)
            if o is None:
                raise TradingError("no such order")
            if actor != "owner" and o.agent_id != actor:
                raise TradingError("that order belongs to another agent")
            if o.status in TERMINAL_ORDER:
                return o
            broker, cid = self.brokers[o.broker], o.client_order_id
        try:
            broker.cancel(cid)
        except BrokerError as exc:
            raise TradingError(f"broker refused cancel: {exc}") from exc
        with self.Session.begin() as s:
            self._audit(s, actor, "order_cancel_requested", ref=cid)
        self._sync_order(order_id)
        with self.Session() as s:
            return s.get(Order, order_id)

    @_serialized
    def reconcile(self) -> dict:
        """Bring every open order in line with what the broker says.

        Safe to run at any time and any number of times.
        """
        with self.Session() as s:
            ids = [o.id for o in s.scalars(select(Order).where(
                Order.status.in_([x.value for x in OPEN_ORDER_STATUSES])))]
        changed = 0
        for oid in ids:
            changed += self._sync_order(oid)
        self.expire_stale()
        return {"checked": len(ids), "changed": changed}

    def _sync_order(self, order_id: int) -> int:
        with self.Session() as s:
            o = s.get(Order, order_id)
            broker, cid = self.brokers[o.broker], o.client_order_id
            was_unknown = o.status == OrderStatus.UNKNOWN
        state = broker.get_order(cid)
        fills = broker.fills(cid) if state is not None else []
        with self.Session.begin() as s:
            o = s.get(Order, order_id)
            before = (o.status, o.filled_qty)
            if state is None:
                age = (self.now() - o.created_at).total_seconds()
                if (was_unknown or o.status == OrderStatus.NEW) and age >= self.settings.unknown_order_grace_seconds:
                    # The broker never received it: nothing was placed.
                    self._finish(o, OrderStatus.REJECTED, "broker has no record of this order")
                    self._audit(s, "system", "order_not_at_broker", portfolio_id=o.portfolio_id, ref=cid)
                return int(before != (o.status, o.filled_qty))
            o.broker_order_id = state.broker_order_id
            for f in fills:
                self._apply_fill(s, o, f)
            st = OrderStatus(state.status)
            if state.filled_qty > o.filled_qty:
                # The broker reports more filled than we could record: never
                # treat that as a normal fill. Stop the portfolio for review.
                self._audit(s, "system", "fill_mismatch", portfolio_id=o.portfolio_id, ref=cid,
                            data={"broker_filled": str(state.filled_qty), "recorded": str(o.filled_qty)})
                self.halt_in_session(s, "portfolio", o.portfolio_id,
                                     f"order {cid}: broker filled {state.filled_qty}, recorded {o.filled_qty}")
                o.status = OrderStatus.UNKNOWN.value
                o.status_detail = "fill mismatch; needs review"
                o.updated_at = self.now()
                return 1
            if st in TERMINAL_ORDER:
                self._finish(o, st, state.detail or None)
            elif o.filled_qty > 0:
                o.status = OrderStatus.PARTIALLY_FILLED.value
            else:
                o.status = OrderStatus.SUBMITTED.value
            o.updated_at = self.now()
            return int(before != (o.status, o.filled_qty))

    def _finish(self, o: Order, status: OrderStatus, detail: str | None) -> None:
        o.status = OrderStatus(status).value
        if detail:
            o.status_detail = detail
        o.reserved_cash = ZERO
        o.updated_at = self.now()

    def _apply_fill(self, s: Session, o: Order, f: BrokerFill) -> None:
        exists = s.scalar(select(Fill).where(Fill.broker == o.broker, Fill.broker_fill_id == f.broker_fill_id))
        if exists is not None:
            if exists.order_id != o.id:
                self._audit(s, "system", "fill_id_collision", portfolio_id=o.portfolio_id,
                            ref=o.client_order_id, data={"broker_fill_id": f.broker_fill_id})
            return  # idempotent: each execution is counted exactly once
        remaining = o.qty - o.filled_qty
        if f.qty <= 0 or f.qty > remaining:
            self._audit(s, "system", "fill_mismatch", portfolio_id=o.portfolio_id, ref=o.client_order_id,
                        data={"fill_qty": str(f.qty), "remaining": str(remaining)})
            self.halt_in_session(s, "portfolio", o.portfolio_id, "fill did not match order; needs review")
            return
        p = s.get(Portfolio, o.portfolio_id)
        pos = s.scalar(select(Position).where(Position.portfolio_id == p.id, Position.symbol == o.symbol))
        realized = ZERO
        if o.side == "buy":
            cost = f.qty * f.price + f.fees
            p.cash = p.cash - cost
            if pos is None:
                pos = Position(portfolio_id=p.id, symbol=o.symbol, qty=f.qty, avg_cost=cost / f.qty)
                s.add(pos)
            else:
                total = pos.avg_cost * pos.qty + cost
                pos.qty = pos.qty + f.qty
                pos.avg_cost = total / pos.qty
            # Shrink the cash hold in proportion to what's left.
            if remaining > 0:
                per_share = o.reserved_cash / remaining
                o.reserved_cash = max(ZERO, per_share * (remaining - f.qty))
        else:
            if pos is None or pos.qty < f.qty:
                self._audit(s, "system", "sell_without_position", portfolio_id=p.id, ref=o.client_order_id)
                self.halt_in_session(s, "portfolio", p.id, "sell fill without a matching position")
                return
            proceeds = f.qty * f.price - f.fees
            p.cash = p.cash + proceeds
            realized = cents(proceeds - pos.avg_cost * f.qty)
            p.realized_pnl = p.realized_pnl + realized
            pos.qty = pos.qty - f.qty
            if pos.qty == 0:
                s.delete(pos)
        p.fees_paid = p.fees_paid + f.fees
        o.filled_qty = o.filled_qty + f.qty
        s.add(Fill(
            order_id=o.id,
            portfolio_id=p.id,
            broker=o.broker,
            broker_fill_id=f.broker_fill_id,
            symbol=f.symbol,
            side=f.side,
            qty=f.qty,
            price=f.price,
            fees=f.fees,
            realized_pnl=realized,
            filled_at=f.at,
        ))
        self._audit(s, "system", "fill", portfolio_id=p.id, ref=o.client_order_id,
                    data={"qty": str(f.qty), "price": str(f.price), "fees": str(f.fees),
                          "realized": str(realized)})

    @_serialized
    def void_lost_order(self, order_id: int, note: str) -> Order:
        """Owner repair: an order whose fills were lost (the position stays as booked).

        Marks it canceled with a note so it no longer looks filled. Positions
        and cash are not changed; sell any leftover position with a normal order.
        """
        with self.Session.begin() as s:
            o = s.get(Order, order_id)
            if o is None:
                raise TradingError("no such order")
            before = {"status": str(o.status), "filled_qty": str(o.filled_qty)}
            self._finish(o, OrderStatus.CANCELED, f"voided by owner: {note}")
            self._audit(s, "owner", "order_voided", portfolio_id=o.portfolio_id, ref=o.client_order_id,
                        data={"before": before, "note": note})
            return o

    def halt_in_session(self, s: Session, scope: str, target: str, reason: str) -> None:
        if s.scalar(select(Halt).where(Halt.scope == scope, Halt.target == target)) is None:
            s.add(Halt(scope=scope, target=target, reason=reason))
        self._audit(s, "system", "halt_on", data={"scope": scope, "target": target, "reason": reason})

    # ------------------------------------------------------------- valuation
    def _mark(self, pos: Position) -> Decimal:
        q = self.market.quote(pos.symbol)
        if q is not None and q.bid > 0:
            return pos.qty * q.bid
        if q is not None and q.last > 0:
            return pos.qty * q.last
        return pos.qty * pos.avg_cost  # no quote: carry at cost

    def _equity(self, s: Session, p: Portfolio) -> Decimal:
        positions = s.scalars(select(Position).where(Position.portfolio_id == p.id))
        return p.cash + sum((self._mark(x) for x in positions), ZERO)

    def _open_orders(self, s: Session, portfolio_id: str) -> list[Order]:
        return list(s.scalars(select(Order).where(
            Order.portfolio_id == portfolio_id,
            Order.status.in_([x.value for x in OPEN_ORDER_STATUSES]))))

    def _reserved_cash(self, s: Session, portfolio_id: str) -> Decimal:
        return sum((o.reserved_cash for o in self._open_orders(s, portfolio_id) if o.side == "buy"), ZERO)

    def _reserved_sell_qty(self, s: Session, portfolio_id: str, symbol: str) -> Decimal:
        return sum((o.qty - o.filled_qty for o in self._open_orders(s, portfolio_id)
                    if o.side == "sell" and o.symbol == symbol), ZERO)

    def _day_start_equity(self, s: Session, p: Portfolio, equity: Decimal) -> Decimal:
        day = self.now().astimezone(NY).date()
        mark = s.scalar(select(DayMark).where(DayMark.portfolio_id == p.id, DayMark.day == day))
        if mark is None:
            mark = DayMark(portfolio_id=p.id, day=day, start_equity=equity)
            s.add(mark)
            s.flush()
        return mark.start_equity

    # -------------------------------------------------------------- read API
    def portfolio_view(self, portfolio_id: str) -> dict:
        with self.Session() as s:
            p = self._portfolio(s, portfolio_id)
            positions = list(s.scalars(select(Position).where(Position.portfolio_id == p.id)))
            equity = self._equity(s, p)
            reserved = self._reserved_cash(s, p.id)
            return {
                "id": p.id,
                "agent_id": p.agent_id,
                "name": p.name,
                "broker": p.broker,
                "mode": str(Mode(p.mode).value),
                "starting_cash": str(p.starting_cash),
                "cash": str(cents(p.cash)),
                "cash_available": str(cents(p.cash - reserved)),
                "equity": str(cents(equity)),
                "net_pnl": str(cents(equity - p.starting_cash)),
                "realized_pnl": str(cents(p.realized_pnl)),
                "fees_paid": str(cents(p.fees_paid)),
                "positions": [
                    {"symbol": x.symbol, "qty": str(x.qty), "avg_cost": str(cents(x.avg_cost)),
                     "market_value": str(cents(self._mark(x)))}
                    for x in positions
                ],
                "limits": {
                    "max_position_pct": str(p.max_position_pct),
                    "max_open_positions": p.max_open_positions,
                    "daily_loss_halt_pct": str(p.daily_loss_halt_pct),
                    "min_expected_net_profit": str(p.min_expected_net_profit),
                    "max_orders_per_minute": p.max_orders_per_minute,
                    "min_share_price": str(p.min_share_price),
                    "allow_extended_hours": p.allow_extended_hours,
                    "symbol_allowlist": p.symbol_allowlist,
                },
            }

    def agent_ids(self) -> list[str]:
        with self.Session() as s:
            return list(s.scalars(select(Agent.id).order_by(Agent.id)))

    def portfolios_for(self, agent_id: str | None = None) -> list[str]:
        with self.Session() as s:
            q = select(Portfolio.id)
            if agent_id is not None:
                q = q.where(Portfolio.agent_id == agent_id)
            return list(s.scalars(q.order_by(Portfolio.id)))

    def orders_for(self, portfolio_id: str, limit: int = 100) -> list[Order]:
        with self.Session() as s:
            return list(s.scalars(select(Order).where(Order.portfolio_id == portfolio_id)
                                  .order_by(Order.id.desc()).limit(limit)))

    def fills_for(self, portfolio_id: str, limit: int = 200) -> list[Fill]:
        with self.Session() as s:
            return list(s.scalars(select(Fill).where(Fill.portfolio_id == portfolio_id)
                                  .order_by(Fill.id.desc()).limit(limit)))

    def get_proposal(self, proposal_id: int) -> Proposal:
        with self.Session() as s:
            return self._proposal(s, proposal_id)

    def get_order(self, order_id: int) -> Order | None:
        with self.Session() as s:
            return s.get(Order, order_id)

    def standings(self) -> list[dict]:
        rows = []
        with self.Session() as s:
            for p in s.scalars(select(Portfolio).order_by(Portfolio.id)):
                equity = self._equity(s, p)
                sells = list(s.scalars(select(Fill).where(Fill.portfolio_id == p.id, Fill.side == "sell")))
                wins = sum(1 for f in sells if f.realized_pnl > 0)
                rows.append({
                    "portfolio_id": p.id,
                    "agent_id": p.agent_id,
                    "mode": Mode(p.mode).value,
                    "broker": p.broker,
                    "starting_cash": str(p.starting_cash),
                    "equity": str(cents(equity)),
                    "net_pnl": str(cents(equity - p.starting_cash)),
                    "return_pct": str(((equity - p.starting_cash) / p.starting_cash * 100)
                                      .quantize(Decimal("0.01"))),
                    "realized_pnl": str(cents(p.realized_pnl)),
                    "fees_paid": str(cents(p.fees_paid)),
                    "closing_fills": len(sells),
                    "win_rate_pct": (str((Decimal(wins) / len(sells) * 100).quantize(Decimal("0.1")))
                                     if sells else None),
                })
        rows.sort(key=lambda r: Decimal(r["return_pct"]), reverse=True)
        return rows

    def audit_log(self, limit: int = 200, portfolio_id: str | None = None) -> list[dict]:
        with self.Session() as s:
            q = select(AuditEvent).order_by(AuditEvent.id.desc()).limit(limit)
            if portfolio_id:
                q = q.where(AuditEvent.portfolio_id == portfolio_id)
            return [{"at": e.at.isoformat(), "actor": e.actor, "kind": e.kind,
                     "portfolio_id": e.portfolio_id, "ref": e.ref, "data": e.data}
                    for e in s.scalars(q)]

    # ---------------------------------------------------------------- helpers
    def _agent(self, s: Session, agent_id: str) -> Agent:
        a = s.get(Agent, agent_id)
        if a is None:
            raise TradingError(f"no agent {agent_id}")
        return a

    def _portfolio(self, s: Session, portfolio_id: str) -> Portfolio:
        p = s.get(Portfolio, portfolio_id)
        if p is None:
            raise TradingError(f"no portfolio {portfolio_id}")
        return p

    def _proposal(self, s: Session, proposal_id: int) -> Proposal:
        prop = s.get(Proposal, proposal_id)
        if prop is None:
            raise TradingError(f"no proposal {proposal_id}")
        return prop

    def _audit(self, s: Session, actor: str, kind: str, portfolio_id: str | None = None,
               ref: str | None = None, data: dict | None = None) -> None:
        s.add(AuditEvent(at=self.now(), actor=actor, kind=kind, portfolio_id=portfolio_id,
                         ref=ref, data=data or {}))


def _opt(v):
    return None if v is None else D(v)


def _fail(name: str, detail: str) -> dict:
    return {"approved": False, "checks": [{"name": name, "ok": False, "detail": detail}]}


def _add_missing_columns(engine) -> None:
    """Tiny forward-only migration for columns added after a database was created."""
    from sqlalchemy import inspect, text

    cols = {c["name"] for c in inspect(engine).get_columns("orders")}
    if "stop_trigger" not in cols:
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE orders ADD COLUMN stop_trigger VARCHAR(40)"))
