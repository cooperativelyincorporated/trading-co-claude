"""MCP connector (Streamable HTTP, JSON responses) at /mcp.

Any agent app that can add a remote MCP server connects with:
    URL:     https://<server>/mcp
    Header:  Authorization: Bearer <that agent's key>
The tools are the same as the REST API and go through the same risk engine.
"""

from __future__ import annotations

import json
from decimal import Decimal

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse, Response

from .core import ProposalIn, TradingCore, TradingError

SUPPORTED_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]

_NUM = {"type": ["number", "string"]}

TOOLS = [
    {
        "name": "my_portfolios",
        "description": "List your portfolios with cash, positions, equity, mode and risk limits.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_quote",
        "description": "Latest bid/ask for a US stock or ETF, with the time it was observed.",
        "inputSchema": {"type": "object", "properties": {"symbol": {"type": "string"}}, "required": ["symbol"]},
    },
    {
        "name": "propose_trade",
        "description": (
            "Propose BUY, SELL or HOLD for one of your portfolios. Every proposal is checked by the risk "
            "engine: cash only, whole shares, no shorting, fresh quotes, and a BUY must include target_price "
            "with at least $1.00 expected profit after round-trip costs. Depending on the portfolio's mode "
            "the order runs at once or waits for the owner's approval. A HOLD is recorded and scored too."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "portfolio_id": {"type": "string"},
                "action": {"type": "string", "enum": ["BUY", "SELL", "HOLD"]},
                "symbol": {"type": "string"},
                "qty": _NUM,
                "order_type": {"type": "string", "enum": ["market", "limit"], "default": "market"},
                "limit_price": _NUM,
                "target_price": _NUM,
                "stop_price": _NUM,
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                "thesis": {"type": "string", "description": "Why, in a sentence or two. Cite evidence."},
                "idempotency_key": {"type": "string", "description": "Reuse to safely retry without duplicates."},
            },
            "required": ["portfolio_id", "action"],
        },
    },
    {
        "name": "get_proposal",
        "description": "Status and full risk report for one of your proposals.",
        "inputSchema": {"type": "object", "properties": {"proposal_id": {"type": "integer"}},
                        "required": ["proposal_id"]},
    },
    {
        "name": "my_orders",
        "description": "Your recent orders for a portfolio, with broker-confirmed filled quantity.",
        "inputSchema": {"type": "object", "properties": {"portfolio_id": {"type": "string"}},
                        "required": ["portfolio_id"]},
    },
    {
        "name": "cancel_order",
        "description": "Cancel one of your open orders.",
        "inputSchema": {"type": "object", "properties": {"order_id": {"type": "integer"}}, "required": ["order_id"]},
    },
]


def build_router(core: TradingCore) -> APIRouter:
    from .api import order_view, proposal_view

    router = APIRouter()

    def call_tool(agent_id: str, name: str, args: dict):
        if name == "my_portfolios":
            return [core.portfolio_view(p) for p in core.portfolios_for(agent_id)]
        if name == "get_quote":
            q = core.market.quote(str(args.get("symbol", "")).upper())
            return q.snapshot() if q else {"error": "no quote available"}
        if name == "propose_trade":
            fields = {k: args.get(k) for k in ProposalIn.__dataclass_fields__ if k in args}
            for k in ("qty", "limit_price", "target_price", "stop_price", "confidence"):
                if fields.get(k) is not None:
                    fields[k] = Decimal(str(fields[k]))
            return proposal_view(core.submit_proposal(agent_id, ProposalIn(**fields)))
        if name == "get_proposal":
            p = core.get_proposal(int(args["proposal_id"]))
            if p.agent_id != agent_id:
                raise TradingError("no such proposal")
            return proposal_view(p)
        if name == "my_orders":
            pid = args["portfolio_id"]
            if pid not in core.portfolios_for(agent_id):
                raise TradingError("no such portfolio")
            return [order_view(o) for o in core.orders_for(pid, limit=50)]
        if name == "cancel_order":
            return order_view(core.cancel_order(agent_id, int(args["order_id"])))
        raise KeyError(name)

    def handle(agent_id: str, msg: dict) -> dict | None:
        mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
        if mid is None:
            return None  # notification
        if method == "initialize":
            asked = params.get("protocolVersion")
            version = asked if asked in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]
            return _ok(mid, {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "trading-co", "version": "0.1.0"},
                "instructions": (
                    f"You are agent '{agent_id}' in Trading Co. Call my_portfolios first. "
                    "Only propose trades you can justify with evidence; HOLD is a valid answer."),
            })
        if method == "ping":
            return _ok(mid, {})
        if method == "tools/list":
            return _ok(mid, {"tools": TOOLS})
        if method == "tools/call":
            name, args = params.get("name"), params.get("arguments") or {}
            try:
                result = call_tool(agent_id, name, args)
                return _ok(mid, {"content": [{"type": "text", "text": json.dumps(result, default=str)}],
                                 "isError": False})
            except KeyError:
                return _err(mid, -32602, f"unknown tool or missing argument: {name}")
            except (TradingError, ValueError, TypeError) as exc:
                return _ok(mid, {"content": [{"type": "text", "text": str(exc)}], "isError": True})
        return _err(mid, -32601, f"method not found: {method}")

    @router.post("/mcp")
    async def mcp(request: Request, authorization: str | None = Header(default=None)):
        token = authorization[7:].strip() if authorization and authorization.lower().startswith("bearer ") else ""
        agent = core.authenticate(token)
        if agent is None:
            return JSONResponse({"error": "invalid or missing agent key"}, status_code=401,
                                headers={"WWW-Authenticate": "Bearer"})
        try:
            body = await request.json()
        except Exception:
            return JSONResponse(_err(None, -32700, "parse error"), status_code=400)
        if isinstance(body, list):
            out = [r for r in (handle(agent.id, m) for m in body) if r is not None]
            return JSONResponse(out) if out else Response(status_code=202)
        r = handle(agent.id, body)
        return JSONResponse(r) if r is not None else Response(status_code=202)

    @router.get("/mcp")
    async def mcp_get():
        return Response(status_code=405, headers={"Allow": "POST"})

    return router


def _ok(mid, result):
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _err(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}
