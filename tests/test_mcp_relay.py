from __future__ import annotations

import json

from fastapi.testclient import TestClient

from test_api import OWNER, H, client
from tradingco.relay import extract_blocks


def rpc(c, key, method, params=None, mid=1):
    return c.post("/mcp", headers=H(key), json={"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}})


def tool(c, key, name, args):
    r = rpc(c, key, "tools/call", {"name": name, "arguments": args}).json()["result"]
    return r["isError"], (json.loads(r["content"][0]["text"]) if not r["isError"] else r["content"][0]["text"])


def test_mcp_handshake_and_tools(core):
    c = client(core)
    key = core.agent_keys["claude"]
    r = rpc(c, key, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}})
    assert r.json()["result"]["protocolVersion"] == "2025-06-18"
    assert c.post("/mcp", headers=H(key), json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202
    names = {t["name"] for t in rpc(c, key, "tools/list").json()["result"]["tools"]}
    assert {"propose_trade", "my_portfolios", "get_quote", "cancel_order"} <= names

    err, ports = tool(c, key, "my_portfolios", {})
    assert not err and ports[0]["id"] == "claude-3k"
    err, q = tool(c, key, "get_quote", {"symbol": "aapl"})
    assert q["ask"] == "200.02"
    err, p = tool(c, key, "propose_trade", {"portfolio_id": "claude-3k", "action": "BUY", "symbol": "AAPL",
                                            "qty": 2, "target_price": 215, "thesis": "test"})
    assert not err and p["status"] == "approved"
    err, orders = tool(c, key, "my_orders", {"portfolio_id": "claude-3k"})
    assert orders[0]["status"] == "filled"


def test_mcp_isolation_and_auth(core):
    c = client(core)
    assert c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 401
    err, msg = tool(c, core.agent_keys["claude"], "propose_trade",
                    {"portfolio_id": "muse-3k", "action": "BUY", "symbol": "AAPL", "qty": 1, "target_price": 230})
    assert err and "another agent" in msg
    err, msg = tool(c, core.agent_keys["claude"], "my_orders", {"portfolio_id": "muse-3k"})
    assert err


def test_extract_blocks_from_chat_text():
    text = """Here is my call.
```json
{"agent_id": "grok", "symbol": "NVDA", "action": "buy", "qty": 3, "target_price": 150, "reason": "momentum"}
```
And a second: {"action": "HOLD", "portfolio_id": "grok-5k"} thanks {not json}"""
    blocks = extract_blocks(text)
    assert len(blocks) == 2
    assert blocks[0]["action"] == "BUY" and blocks[0]["thesis"] == "momentum"
    assert blocks[1]["portfolio_id"] == "grok-5k"


def test_owner_relay(core):
    c = client(core)
    text = 'My proposal: {"agent_id": "muse", "action": "BUY", "symbol": "MSFT", "qty": 1, "target_price": 420}'
    r = c.post("/owner/relay", headers=H(OWNER), json={"agent_id": "muse", "text": text,
                                                      "default_portfolio_id": "muse-3k"})
    assert r.status_code == 200 and r.json()[0]["status"] == "approved"
    # A block signed by a different agent is not submitted.
    r = c.post("/owner/relay", headers=H(OWNER), json={"agent_id": "claude", "text": text,
                                                      "default_portfolio_id": "claude-3k"})
    assert "error" in r.json()[0]
    assert c.post("/owner/relay", headers=H(OWNER), json={"agent_id": "muse", "text": "no json"}).status_code == 400
    assert c.post("/owner/relay", json={"agent_id": "muse", "text": text}).status_code == 401
