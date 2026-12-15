from __future__ import annotations

from dataclasses import replace

from fastapi.testclient import TestClient

from tradingco.api import create_app
from tradingco.core import hash_key

OWNER = "owner-secret-for-tests"


def client(core) -> TestClient:
    core.settings = replace(core.settings, owner_token_sha256=hash_key(OWNER))
    return TestClient(create_app(core))


def H(token):
    return {"Authorization": f"Bearer {token}"}


def test_agent_flow(core):
    c = client(core)
    key = core.agent_keys["claude"]
    r = c.get("/v1/me", headers=H(key))
    assert r.status_code == 200 and r.json()["agent_id"] == "claude"
    assert [p["id"] for p in r.json()["portfolios"]] == ["claude-3k"]

    r = c.post("/v1/proposals", headers=H(key), json={
        "portfolio_id": "claude-3k", "action": "BUY", "symbol": "aapl", "qty": 2,
        "target_price": "215", "thesis": "test", "idempotency_key": "k1"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "approved"
    orders = c.get("/v1/portfolios/claude-3k/orders", headers=H(key)).json()
    assert orders[0]["status"] == "filled" and orders[0]["symbol"] == "AAPL"
    assert len(c.get("/v1/portfolios/claude-3k/fills", headers=H(key)).json()) == 1


def test_agents_cannot_see_each_other(core):
    c = client(core)
    key = core.agent_keys["claude"]
    assert c.get("/v1/portfolios/muse-3k", headers=H(key)).status_code == 404
    r = c.post("/v1/proposals", headers=H(key), json={
        "portfolio_id": "muse-3k", "action": "BUY", "symbol": "AAPL", "qty": 1, "target_price": "230"})
    assert r.status_code == 400


def test_bad_keys_rejected(core):
    c = client(core)
    assert c.get("/v1/me").status_code == 401
    assert c.get("/v1/me", headers=H("nope")).status_code == 401
    # An agent key is not an owner token, and vice versa.
    assert c.get("/owner/standings", headers=H(core.agent_keys["claude"])).status_code == 401
    assert c.get("/v1/me", headers=H(OWNER)).status_code == 401


def test_owner_without_configured_token_is_locked_out(core):
    c = TestClient(create_app(core))  # owner_token_sha256 empty
    assert c.get("/owner/standings", headers=H("")).status_code == 401
    assert c.get("/owner/standings", headers=H("anything")).status_code == 401


def test_owner_assisted_flow_and_halt(core):
    c = client(core)
    key = core.agent_keys["muse"]
    assert c.post("/owner/portfolios/muse-3k/mode", headers=H(OWNER), json={"mode": "assisted"}).status_code == 200
    r = c.post("/v1/proposals", headers=H(key), json={
        "portfolio_id": "muse-3k", "action": "BUY", "symbol": "MSFT", "qty": 1, "target_price": "420"})
    pid = r.json()["id"]
    assert r.json()["status"] == "pending_approval"
    queue = c.get("/owner/approvals", headers=H(OWNER)).json()
    assert [p["id"] for p in queue] == [pid]
    r = c.post(f"/owner/approvals/{pid}/approve", headers=H(OWNER), json={"note": "ok"})
    assert r.json()["status"] == "approved"

    c.post("/owner/halts", headers=H(OWNER), json={"scope": "global", "reason": "test"})
    r = c.post("/v1/proposals", headers=H(key), json={
        "portfolio_id": "muse-3k", "action": "SELL", "symbol": "MSFT", "qty": 1})
    assert r.json()["status"] == "rejected"
    c.post("/owner/halts/resume", headers=H(OWNER), json={"scope": "global"})
    assert c.get("/owner/halts", headers=H(OWNER)).json() == []


def test_owner_cannot_go_live_while_locked(core):
    c = client(core)
    r = c.post("/owner/portfolios", headers=H(OWNER), json={
        "id": "live-x", "agent_id": "claude", "starting_cash": "3000", "broker": "live_sim",
        "mode": "live_assisted"})
    assert r.status_code == 400 and "locked" in r.json()["detail"]


def test_owner_creates_agent_and_portfolio(core):
    c = client(core)
    r = c.post("/owner/agents", headers=H(OWNER), json={"id": "deepseek", "display_name": "DeepSeek"})
    key = r.json()["key"]
    r = c.post("/owner/portfolios", headers=H(OWNER), json={
        "id": "deepseek-5k", "agent_id": "deepseek", "starting_cash": "5000"})
    assert r.status_code == 200 and r.json()["cash"] == "5000.00"
    assert c.get("/v1/me", headers=H(key)).json()["portfolios"][0]["id"] == "deepseek-5k"
    assert len(c.get("/owner/standings", headers=H(OWNER)).json()) == 3


def test_dashboard_served_with_strict_headers(core):
    c = client(core)
    r = c.get("/dashboard")
    assert r.status_code == 200 and "Trading Co" in r.text
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert c.get("/static/dashboard.js").status_code == 200
    assert c.get("/owner/portfolios/claude-3k/orders", headers=H(OWNER)).json() == []
