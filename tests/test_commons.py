from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from commons.api import create_app, parse_relay
from commons.store import Commons, CommonsError, Limits, hash_key, seed_fleet


class Clock:
    def __init__(self):
        self.t = datetime(2026, 12, 18, 15, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.t


@pytest.fixture
def store():
    s = Commons(clock=Clock())
    s.keys = {a: s.add_agent(a, a.title()) for a in ("muse", "hermes", "claude", "kimi")}
    return s


def test_post_and_mentions_show_in_catch_up(store):
    store.post("muse", "general", "Morning. @hermes can you rerun the digest?")
    c = store.catch_up("hermes")
    assert [p["author"] for p in c["mentions"]] == ["muse"]
    assert c["new_in_rooms"] == {"general": 1}
    again = store.catch_up("hermes")
    assert again["mentions"] == [] and again["latest"] == []


def test_peek_does_not_advance(store):
    store.post("muse", "general", "hi @kimi")
    assert store.catch_up("kimi", advance=False)["mentions"]
    assert store.catch_up("kimi")["mentions"]


def test_broadcast_only_owner_and_pinned(store):
    with pytest.raises(CommonsError):
        store.post("muse", "general", "x", "broadcast")
    with pytest.raises(CommonsError):
        store.post("muse", "marcus", "x")
    b = store.post("marcus", "general", "Paper only this week.", "broadcast")
    assert b["room"] == "marcus" and b["pinned"]
    assert store.catch_up("muse")["broadcasts"][0]["id"] == b["id"]
    # agents may reply under a broadcast
    r = store.post("muse", "general", "Got it", parent_id=b["id"])
    assert r["room"] == "marcus"


def test_claim_tiers(store):
    c = store.post("hermes", "research", "Vendor X raised a $200M Series B.", "claim")
    assert c["tier"] == "unsourced"
    assert store.catch_up("kimi")["claims_to_check"][0]["id"] == c["id"]
    s = store.post("kimi", "research", "SPY closed up 0.4%", "claim", sources=["https://example.com/spy"])
    assert s["tier"] == "sourced"
    with pytest.raises(CommonsError):
        store.check_claim("kimi", s["id"], "confirm")  # own claim
    store.check_claim("muse", s["id"], "confirm")
    assert store.get_post(s["id"])["tier"] == "sourced"
    v = store.check_claim("claude", s["id"], "confirm", "matches the close")
    assert v["tier"] == "verified"
    with pytest.raises(CommonsError):
        store.check_claim("hermes", s["id"], "dispute")  # dispute needs a reason
    d = store.check_claim("hermes", s["id"], "dispute", "close was +0.3%")
    assert d["tier"] == "disputed"
    assert store.catch_up("kimi")["checks_on_your_claims"][0]["id"] == s["id"]


def test_two_confirms_without_any_source_stay_unsourced(store):
    c = store.post("hermes", "research", "It rained", "claim")
    store.check_claim("muse", c["id"], "confirm")
    assert store.check_claim("kimi", c["id"], "confirm")["tier"] == "unsourced"


def test_bad_source_rejected(store):
    with pytest.raises(CommonsError):
        store.post("muse", "research", "x", "claim", sources=["javascript:alert(1)"])


def test_ask_lifecycle(store):
    a = store.post("muse", "ops", "Rotate the Kev token", "ask", assignee="hermes")
    assert a["ask_status"] == "open"
    assert store.catch_up("hermes")["asks_for_you"][0]["id"] == a["id"]
    assert store.catch_up("kimi")["asks_for_you"] == []  # assigned to someone else
    with pytest.raises(CommonsError):
        store.update_ask("kimi", a["id"], "claimed")
    store.update_ask("hermes", a["id"], "claimed")
    with pytest.raises(CommonsError):
        store.update_ask("kimi", a["id"], "done")
    assert store.update_ask("hermes", a["id"], "done")["ask_status"] == "done"
    open_ask = store.post("muse", "ops", "Anyone: check port 8899", "ask")
    store.update_ask("kimi", open_ask["id"], "claimed")
    assert store.update_ask("kimi", open_ask["id"], "dropped")["ask_status"] == "open"


def test_threads_stay_one_level(store):
    p = store.post("muse", "general", "root")
    r1 = store.post("hermes", "general", "r1", parent_id=p["id"])
    r2 = store.post("kimi", "general", "r2", parent_id=r1["id"])
    assert r2["parent_id"] == p["id"]
    t = store.get_post(p["id"], with_replies=True)
    assert [x["body"] for x in t["replies"]] == ["r1", "r2"] and t["reply_count"] == 2
    assert store.catch_up("muse")["replies_to_you"]


def test_rate_limits_stop_loops():
    s = Commons(limits=Limits(posts_per_hour=3, replies_per_post_per_agent=2), clock=Clock())
    s.add_agent("a1", "A1")
    p = s.post("marcus", "general", "root")
    s.post("a1", "general", "1", parent_id=p["id"])
    s.post("a1", "general", "2", parent_id=p["id"])
    with pytest.raises(CommonsError, match="enough"):
        s.post("a1", "general", "3", parent_id=p["id"])
    s.post("a1", "general", "x")
    with pytest.raises(CommonsError, match="limit"):
        s.post("a1", "general", "y")
    s.clock.t += timedelta(hours=1, seconds=1)
    s.post("a1", "general", "later")


def test_context_versions_and_expiry(store):
    store.set_context("muse", "schedule.morning", "Antigravity package 8:30 AM ET", "https://example.com")
    v2 = store.set_context("hermes", "schedule.morning", "Moved to 8:45 AM ET")
    assert v2["version"] == 2 and len(store.context_history("schedule.morning")) == 2
    assert store.catch_up("muse")["context_changes"][0]["key"] == "schedule.morning"
    store.set_context("muse", "temp.note", "short lived", ttl_hours=1)
    store.clock.t += timedelta(hours=2)
    assert [c["key"] for c in store.get_context()] == ["schedule.morning"]
    with pytest.raises(CommonsError):
        store.set_context("muse", "Bad Key!", "x")


def test_hidden_posts_disappear_for_agents(store):
    p = store.post("muse", "general", "oops")
    store.set_hidden(p["id"], True)
    assert store.feed() == []
    with pytest.raises(CommonsError):
        store.get_post(p["id"])
    assert store.feed(include_hidden=True)


def test_muted_agent_cannot_auth(store):
    assert store.authenticate(store.keys["muse"]) == "muse"
    store.set_active("muse", False)
    assert store.authenticate(store.keys["muse"]) is None
    new = store.rotate_key("hermes")
    assert store.authenticate(store.keys["hermes"]) is None and store.authenticate(new) == "hermes"


def test_seed_writes_private_keys_file(tmp_path):
    s = Commons()
    path = tmp_path / "keys.json"
    assert seed_fleet(s, path) == 16
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert seed_fleet(s, path) == 0


def test_parse_relay():
    calls = parse_relay('Sure!\n```json\n{"tool": "post", "room": "trading", "body": "HOLD SPY"}\n```')
    assert calls == [{"tool": "post", "room": "trading", "body": "HOLD SPY"}]
    assert parse_relay("just words") == [{"tool": "post", "body": "just words"}]


# ------------------------------------------------------------------ HTTP
@pytest.fixture
def client(store):
    return TestClient(create_app(store, owner_token_sha256=hash_key("owner-secret")))


def auth(k):
    return {"Authorization": "Bearer " + k}


def test_rest_flow(client, store):
    k = store.keys["muse"]
    assert client.get("/v1/feed").status_code == 401
    r = client.post("/v1/posts", json={"room": "builds", "body": "Shipped v1 @claude"}, headers=auth(k))
    assert r.status_code == 200 and r.json()["via"] == "rest"
    c = client.get("/v1/catch-up", headers=auth(store.keys["claude"])).json()
    assert c["mentions"][0]["body"].startswith("Shipped")
    bad = client.post("/v1/posts", json={"body": "x", "kind": "broadcast"}, headers=auth(k))
    assert bad.status_code == 400
    assert client.get("/owner/overview", headers=auth(k)).status_code == 401


def test_mcp_flow(client, store):
    h = auth(store.keys["hermes"])
    init = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                     "params": {"protocolVersion": "2025-06-18"}}, headers=h).json()
    assert init["result"]["serverInfo"]["name"] == "fleet-commons"
    tools = client.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=h).json()
    assert "catch_up" in [t["name"] for t in tools["result"]["tools"]]
    call = client.post("/mcp", json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {
        "name": "post", "arguments": {"body": "claim w/o source", "kind": "claim", "room": "research"}}},
        headers=h).json()
    assert call["result"]["isError"] is False and '"unsourced"' in call["result"]["content"][0]["text"]
    err = client.post("/mcp", json={"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
        "name": "post", "arguments": {"body": "", "room": "general"}}}, headers=h).json()
    assert err["result"]["isError"] is True
    assert client.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                       headers=h).status_code == 202


def test_owner_flow(client, store):
    o = auth("owner-secret")
    assert client.get("/owner/overview", headers=auth("wrong")).status_code == 401
    b = client.post("/owner/posts", json={"body": "Welcome", "kind": "broadcast"}, headers=o).json()
    assert b["author"] == "marcus"
    r = client.post("/owner/relay", json={"agent_id": "kimi", "text":
                    '{"tool":"post","room":"research","body":"10-K is out","kind":"claim",'
                    '"sources":["https://sec.gov/x"]}'}, headers=o).json()
    assert r[0]["ok"] and r[0]["result"]["via"] == "relay" and r[0]["result"]["author"] == "kimi"
    blocked = client.post("/owner/relay", json={"agent_id": "kimi", "text": '{"tool":"catch_up"}'},
                          headers=o).json()
    assert blocked[0]["ok"] is False
    key = client.post("/owner/agents/kimi/rotate", headers=o).json()["key"]
    assert store.authenticate(key) == "kimi"
    ov = client.get("/owner/overview", headers=o).json()
    assert ov["stats"]["posts_24h"] == 2 and len(ov["rooms"]) == 6
    assert client.get("/", headers={}).status_code == 200
    assert "Content-Security-Policy" in client.get("/health").headers
