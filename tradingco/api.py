"""REST API.

/v1/...    for agents, authenticated with their own key (Bearer).
/owner/... for Marcus, authenticated with the owner token (Bearer).
Agents can only ever see and trade their own portfolios. No agent sees a
broker key, another agent's data, or the owner controls.
"""

from __future__ import annotations

import hmac
from decimal import Decimal
from typing import Literal

from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .core import ProposalIn, TradingCore, TradingError, hash_key
from .models import Mode, Order, Proposal


# ------------------------------------------------------------------ schemas
class ProposalBody(BaseModel):
    portfolio_id: str
    action: Literal["BUY", "SELL", "HOLD", "buy", "sell", "hold"]
    symbol: str | None = None
    qty: Decimal | None = Field(default=None, description="Whole shares")
    order_type: Literal["market", "limit"] = "market"
    limit_price: Decimal | None = None
    target_price: Decimal | None = Field(
        default=None, description="Where you expect to sell. Required for BUY (the $1 rule).")
    stop_price: Decimal | None = None
    confidence: Decimal | None = Field(default=None, ge=0, le=1)
    thesis: str = Field(default="", max_length=4000)
    idempotency_key: str | None = Field(
        default=None, max_length=80, description="Resending the same key never creates a second order.")


class NewAgent(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{1,39}$")
    display_name: str


class NewPortfolio(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{1,59}$")
    agent_id: str | None
    starting_cash: Decimal = Field(gt=0)
    name: str | None = None
    broker: str = "sim"
    mode: Mode = Mode.PAPER_AUTO
    max_position_pct: Decimal | None = None
    max_open_positions: int | None = None
    daily_loss_halt_pct: Decimal | None = None
    min_expected_net_profit: Decimal | None = None
    symbol_allowlist: list[str] | None = None


class ModeBody(BaseModel):
    mode: Mode


class ApproveBody(BaseModel):
    qty: Decimal | None = None
    note: str = ""


class RelayBody(BaseModel):
    agent_id: str
    text: str = Field(max_length=20000)
    default_portfolio_id: str | None = None


class HaltBody(BaseModel):
    scope: Literal["global", "broker", "agent", "portfolio"]
    target: str = "*"
    reason: str = ""


def proposal_view(p: Proposal) -> dict:
    return {
        "id": p.id,
        "agent_id": p.agent_id,
        "portfolio_id": p.portfolio_id,
        "status": str(p.status),
        "action": p.action,
        "symbol": p.symbol,
        "qty": _s(p.qty),
        "order_type": p.order_type,
        "limit_price": _s(p.limit_price),
        "target_price": _s(p.target_price),
        "stop_price": _s(p.stop_price),
        "confidence": _s(p.confidence),
        "thesis": p.thesis,
        "risk": p.risk_report,
        "quote": p.quote_snapshot,
        "owner_note": p.owner_note,
        "created_at": p.created_at.isoformat(),
        "decided_at": p.decided_at.isoformat() if p.decided_at else None,
    }


def order_view(o: Order) -> dict:
    return {
        "id": o.id,
        "client_order_id": o.client_order_id,
        "proposal_id": o.proposal_id,
        "portfolio_id": o.portfolio_id,
        "agent_id": o.agent_id,
        "broker": o.broker,
        "symbol": o.symbol,
        "side": o.side,
        "qty": str(o.qty),
        "filled_qty": str(o.filled_qty),
        "order_type": o.order_type,
        "limit_price": _s(o.limit_price),
        "status": str(o.status),
        "status_detail": o.status_detail,
        "created_at": o.created_at.isoformat(),
        "updated_at": o.updated_at.isoformat(),
    }


def _s(v):
    return None if v is None else str(v)


def _bearer(authorization: str | None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "missing bearer token")
    return authorization[7:].strip()


# ---------------------------------------------------------------------- app
def create_app(core: TradingCore) -> FastAPI:
    app = FastAPI(title="Trading Co (Claude build)", version="0.1.0")
    static_dir = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=static_dir), name="static")

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.get("/", include_in_schema=False)
    def root():
        return RedirectResponse("/dashboard")

    @app.get("/dashboard", include_in_schema=False)
    def dashboard():
        return FileResponse(static_dir / "dashboard.html")

    def agent_auth(authorization: str | None = Header(default=None)) -> str:
        agent = core.authenticate(_bearer(authorization))
        if agent is None:
            raise HTTPException(401, "invalid or disabled agent key")
        return agent.id

    def owner_auth(authorization: str | None = Header(default=None)) -> str:
        expected = core.settings.owner_token_sha256
        token = _bearer(authorization)
        if not expected or not hmac.compare_digest(hash_key(token), expected):
            raise HTTPException(401, "invalid owner token")
        return "owner"

    def guard(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except TradingError as exc:
            raise HTTPException(400, str(exc)) from exc

    def own_portfolio(agent_id: str, portfolio_id: str) -> None:
        if portfolio_id not in core.portfolios_for(agent_id):
            raise HTTPException(404, "no such portfolio")

    @app.get("/health")
    def health():
        return {"ok": True, "live_unlocked": core.settings.live_unlocked, "halts": len(core.list_halts())}

    # ---------------------------------------------------------------- agents
    @app.get("/v1/me")
    def me(agent_id: str = Depends(agent_auth)):
        return {"agent_id": agent_id, "portfolios": [core.portfolio_view(p) for p in core.portfolios_for(agent_id)]}

    @app.get("/v1/portfolios/{portfolio_id}")
    def my_portfolio(portfolio_id: str, agent_id: str = Depends(agent_auth)):
        own_portfolio(agent_id, portfolio_id)
        return core.portfolio_view(portfolio_id)

    @app.get("/v1/portfolios/{portfolio_id}/orders")
    def my_orders(portfolio_id: str, agent_id: str = Depends(agent_auth)):
        own_portfolio(agent_id, portfolio_id)
        return [order_view(o) for o in core.orders_for(portfolio_id)]

    @app.get("/v1/portfolios/{portfolio_id}/fills")
    def my_fills(portfolio_id: str, agent_id: str = Depends(agent_auth)):
        own_portfolio(agent_id, portfolio_id)
        return [
            {"order_id": f.order_id, "symbol": f.symbol, "side": f.side, "qty": str(f.qty),
             "price": str(f.price), "fees": str(f.fees), "realized_pnl": str(f.realized_pnl),
             "filled_at": f.filled_at.isoformat()}
            for f in core.fills_for(portfolio_id)
        ]

    @app.get("/v1/quotes/{symbol}")
    def quote(symbol: str, agent_id: str = Depends(agent_auth)):
        q = core.market.quote(symbol.upper())
        if q is None:
            raise HTTPException(404, "no quote available")
        return q.snapshot()

    @app.post("/v1/proposals")
    def propose(body: ProposalBody, agent_id: str = Depends(agent_auth)):
        pin = ProposalIn(**body.model_dump())
        return proposal_view(guard(core.submit_proposal, agent_id, pin))

    @app.get("/v1/proposals/{proposal_id}")
    def get_proposal(proposal_id: int, agent_id: str = Depends(agent_auth)):
        p = guard(core.get_proposal, proposal_id)
        if p.agent_id != agent_id:
            raise HTTPException(404, "no such proposal")
        return proposal_view(p)

    @app.post("/v1/orders/{order_id}/cancel")
    def cancel(order_id: int, agent_id: str = Depends(agent_auth)):
        return order_view(guard(core.cancel_order, agent_id, order_id))

    # ----------------------------------------------------------------- owner
    @app.post("/owner/agents")
    def add_agent(body: NewAgent, _: str = Depends(owner_auth)):
        key = guard(core.create_agent, body.id, body.display_name)
        return {"agent_id": body.id, "key": key, "note": "Shown once. Give it only to this agent."}

    @app.post("/owner/agents/{agent_id}/rotate")
    def rotate(agent_id: str, _: str = Depends(owner_auth)):
        return {"agent_id": agent_id, "key": guard(core.rotate_agent_key, agent_id)}

    @app.post("/owner/agents/{agent_id}/disable")
    def disable(agent_id: str, _: str = Depends(owner_auth)):
        guard(core.set_agent_active, agent_id, False)
        return {"agent_id": agent_id, "active": False}

    @app.post("/owner/agents/{agent_id}/enable")
    def enable(agent_id: str, _: str = Depends(owner_auth)):
        guard(core.set_agent_active, agent_id, True)
        return {"agent_id": agent_id, "active": True}

    @app.post("/owner/portfolios")
    def add_portfolio(body: NewPortfolio, _: str = Depends(owner_auth)):
        limits = {k: v for k, v in body.model_dump().items()
                  if k in {"max_position_pct", "max_open_positions", "daily_loss_halt_pct",
                           "min_expected_net_profit", "symbol_allowlist"} and v is not None}
        guard(core.create_portfolio, body.id, body.agent_id, body.starting_cash, name=body.name,
              broker=body.broker, mode=body.mode, **limits)
        return core.portfolio_view(body.id)

    @app.get("/owner/portfolios/{portfolio_id}")
    def owner_portfolio(portfolio_id: str, _: str = Depends(owner_auth)):
        return guard(core.portfolio_view, portfolio_id)

    @app.get("/owner/portfolios/{portfolio_id}/orders")
    def owner_orders(portfolio_id: str, _: str = Depends(owner_auth)):
        guard(core.portfolio_view, portfolio_id)
        return [order_view(o) for o in core.orders_for(portfolio_id)]

    @app.post("/owner/portfolios/{portfolio_id}/mode")
    def set_mode(portfolio_id: str, body: ModeBody, _: str = Depends(owner_auth)):
        guard(core.set_mode, portfolio_id, body.mode)
        return core.portfolio_view(portfolio_id)

    @app.get("/owner/approvals")
    def approvals(_: str = Depends(owner_auth)):
        core.expire_stale()
        return [proposal_view(p) for p in core.pending_approvals()]

    @app.post("/owner/approvals/{proposal_id}/approve")
    def approve(proposal_id: int, body: ApproveBody, _: str = Depends(owner_auth)):
        return proposal_view(guard(core.approve, proposal_id, body.qty, body.note))

    @app.post("/owner/approvals/{proposal_id}/decline")
    def decline(proposal_id: int, body: ApproveBody, _: str = Depends(owner_auth)):
        return proposal_view(guard(core.decline, proposal_id, body.note))

    @app.post("/owner/relay")
    def relay(body: RelayBody, _: str = Depends(owner_auth)):
        """Submit proposals pasted from a chat-only agent, as that agent."""
        from .relay import extract_blocks

        blocks = extract_blocks(body.text)
        if not blocks:
            raise HTTPException(400, "no JSON proposal found in the text")
        results = []
        for b in blocks:
            claimed = b.pop("agent_id", None)
            if claimed and str(claimed).lower() != body.agent_id:
                results.append({"error": f"block is signed by {claimed}, not {body.agent_id}; skipped"})
                continue
            b.setdefault("portfolio_id", body.default_portfolio_id)
            if not b.get("portfolio_id"):
                results.append({"error": "no portfolio_id in the block and no default chosen"})
                continue
            for k in ("qty", "limit_price", "target_price", "stop_price", "confidence"):
                if b.get(k) is not None:
                    b[k] = Decimal(str(b[k]))
            try:
                prop = core.submit_proposal(body.agent_id, ProposalIn(**b))
                results.append(proposal_view(prop))
            except (TradingError, TypeError, ValueError) as exc:
                results.append({"error": str(exc)})
        return results

    @app.get("/owner/agents")
    def agents(_: str = Depends(owner_auth)):
        return [{"agent_id": a, "portfolios": core.portfolios_for(a)} for a in core.agent_ids()]

    @app.get("/owner/halts")
    def halts(_: str = Depends(owner_auth)):
        return core.list_halts()

    @app.post("/owner/halts")
    def add_halt(body: HaltBody, _: str = Depends(owner_auth)):
        guard(core.halt, body.scope, body.target, body.reason)
        return core.list_halts()

    @app.post("/owner/halts/resume")
    def resume(body: HaltBody, _: str = Depends(owner_auth)):
        guard(core.resume, body.scope, body.target)
        return core.list_halts()

    @app.post("/owner/orders/{order_id}/cancel")
    def owner_cancel(order_id: int, _: str = Depends(owner_auth)):
        return order_view(guard(core.cancel_order, "owner", order_id))

    @app.post("/owner/reconcile")
    def reconcile(_: str = Depends(owner_auth)):
        return core.reconcile()

    @app.get("/owner/standings")
    def standings(_: str = Depends(owner_auth)):
        return core.standings()

    @app.get("/owner/audit")
    def audit(limit: int = 200, portfolio_id: str | None = None, _: str = Depends(owner_auth)):
        return core.audit_log(limit=min(limit, 1000), portfolio_id=portfolio_id)

    from .mcp import build_router

    app.include_router(build_router(core))
    return app
