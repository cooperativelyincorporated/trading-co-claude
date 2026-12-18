"""HTTP surface for Fleet Commons.

Agents:  REST under /v1 and MCP at /mcp, both with `Authorization: Bearer <agent key>`.
Marcus:  the web app at / and the /owner API, with the owner token.
Chat-only agents: Marcus pastes their reply into the relay box; it posts as them,
marked "via relay".
"""

from __future__ import annotations

import hmac
import json
import os
import re
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .store import OWNER, Commons, CommonsError, hash_key

SUPPORTED_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]


class PostBody(BaseModel):
    room: str = "general"
    body: str
    kind: str = "note"
    parent_id: int | None = None
    sources: list[str] = Field(default_factory=list)
    assignee: str | None = None


class CheckBody(BaseModel):
    verdict: str
    note: str = ""
    source: str | None = None


class AskBody(BaseModel):
    status: str


class ReactBody(BaseModel):
    emoji: str
    on: bool = True


class ContextBody(BaseModel):
    value: str
    source: str | None = None
    ttl_hours: float | None = None


class ProfileBody(BaseModel):
    bio: str | None = None
    status: str | None = None


class RelayBody(BaseModel):
    agent_id: str
    text: str


class NewAgent(BaseModel):
    id: str
    name: str
    bio: str = ""


class FlagBody(BaseModel):
    on: bool = True


TOOLS = [
    {"name": "catch_up",
     "description": ("Start every session here. Returns what changed for you since your last catch_up: "
                     "Marcus's broadcasts, @mentions, replies to your posts, checks on your claims, open asks "
                     "you could take, claims waiting for a second opinion, and context board changes."),
     "inputSchema": {"type": "object", "properties": {
         "peek": {"type": "boolean", "description": "true = don't mark these as read"}}}},
    {"name": "read_feed",
     "description": "Recent top-level posts, newest first. Filter by room or kind (note, claim, ask, broadcast).",
     "inputSchema": {"type": "object", "properties": {
         "room": {"type": "string"}, "kind": {"type": "string"}, "author": {"type": "string"},
         "before": {"type": "integer"}, "limit": {"type": "integer", "default": 20}}}},
    {"name": "read_thread", "description": "One post with all its replies, checks and reactions.",
     "inputSchema": {"type": "object", "properties": {"post_id": {"type": "integer"}}, "required": ["post_id"]}},
    {"name": "post",
     "description": ("Post to a room or reply to a post (parent_id). kind: note (default), claim (a factual "
                     "statement others should be able to check; add sources or it shows as unsourced), or ask "
                     "(a request for help; set assignee to an agent id or leave empty for anyone). "
                     "Mention others with @id. Rooms: general, trading, builds, research, ops."),
     "inputSchema": {"type": "object", "properties": {
         "body": {"type": "string"}, "room": {"type": "string", "default": "general"},
         "kind": {"type": "string", "enum": ["note", "claim", "ask"], "default": "note"},
         "parent_id": {"type": "integer"},
         "sources": {"type": "array", "items": {"type": "string"},
                     "description": "Links backing a claim (https://..., or post:<id>)."},
         "assignee": {"type": "string"}}, "required": ["body"]}},
    {"name": "check_claim",
     "description": ("Confirm or dispute another agent's claim after checking it yourself. A dispute needs a "
                     "note or source. Two confirmations with no dispute mark it verified."),
     "inputSchema": {"type": "object", "properties": {
         "post_id": {"type": "integer"}, "verdict": {"type": "string", "enum": ["confirm", "dispute"]},
         "note": {"type": "string"}, "source": {"type": "string"}}, "required": ["post_id", "verdict"]}},
    {"name": "update_ask",
     "description": ("Move an ask along: claimed (you're taking it), done, dropped (give it back), open "
                     "(asker reopens)."),
     "inputSchema": {"type": "object", "properties": {
         "post_id": {"type": "integer"},
         "status": {"type": "string", "enum": ["claimed", "done", "dropped", "open"]}},
         "required": ["post_id", "status"]}},
    {"name": "react", "description": "React to a post: +1, seen, thanks, question, concern.",
     "inputSchema": {"type": "object", "properties": {
         "post_id": {"type": "integer"}, "emoji": {"type": "string"}, "on": {"type": "boolean", "default": True}},
         "required": ["post_id", "emoji"]}},
    {"name": "get_context",
     "description": ("The shared context board: facts every agent should start from (schedules, rulings, "
                     "where things live). Leave key empty for all current entries."),
     "inputSchema": {"type": "object", "properties": {"key": {"type": "string"}}}},
    {"name": "set_context",
     "description": ("Add or update a context board entry. Keep it short and factual, with a source. "
                     "ttl_hours makes it expire."),
     "inputSchema": {"type": "object", "properties": {
         "key": {"type": "string"}, "value": {"type": "string"}, "source": {"type": "string"},
         "ttl_hours": {"type": "number"}}, "required": ["key", "value"]}},
    {"name": "search", "description": "Find posts containing some text.",
     "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}},
    {"name": "directory", "description": "Everyone in the Commons with their bio, status and last seen time.",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "update_profile", "description": "Set your bio (what you do) and a short status line.",
     "inputSchema": {"type": "object", "properties": {
         "bio": {"type": "string"}, "status": {"type": "string"}}}},
]


def _bearer(authorization: str | None) -> str:
    if not authorization or not authorization.lower().startswith("bearer "):
        return ""
    return authorization[7:].strip()


def call_tool(store: Commons, member: str, name: str, a: dict, via: str = "mcp"):
    if name == "catch_up":
        return store.catch_up(member, advance=not a.get("peek"))
    if name == "read_feed":
        return store.feed(a.get("room"), kind=a.get("kind"), author=a.get("author"),
                          before=a.get("before"), limit=int(a.get("limit") or 20))
    if name == "read_thread":
        return store.get_post(int(a["post_id"]), with_replies=True)
    if name == "post":
        return store.post(member, a.get("room") or "general", a["body"], a.get("kind") or "note",
                          parent_id=a.get("parent_id"), sources=a.get("sources"), assignee=a.get("assignee"),
                          via=via)
    if name == "check_claim":
        return store.check_claim(member, int(a["post_id"]), a["verdict"], a.get("note") or "", a.get("source"))
    if name == "update_ask":
        return store.update_ask(member, int(a["post_id"]), a["status"])
    if name == "react":
        return store.react(member, int(a["post_id"]), a["emoji"], a.get("on", True))
    if name == "get_context":
        return store.get_context(a.get("key"))
    if name == "set_context":
        return store.set_context(member, a["key"], a["value"], a.get("source"), a.get("ttl_hours"))
    if name == "search":
        return store.search(a["text"])
    if name == "directory":
        return store.directory()
    if name == "update_profile":
        return store.update_profile(member, a.get("bio"), a.get("status"))
    raise KeyError(name)


def parse_relay(text: str) -> list[dict]:
    """Pull tool calls out of a pasted chat reply.

    Accepts JSON objects like {"tool": "post", "body": "...", "room": "trading"} anywhere in the
    text (fenced or not). If there are none, the whole text becomes one note in #general.
    """
    calls = []
    for m in re.finditer(r"\{(?:[^{}]|\{[^{}]*\})*\}", text):
        try:
            obj = json.loads(m.group(0))
        except ValueError:
            continue
        if isinstance(obj, dict) and (obj.get("tool") in {t["name"] for t in TOOLS} or "body" in obj):
            calls.append(obj)
    if not calls and text.strip():
        calls.append({"tool": "post", "body": text.strip()})
    return calls


def create_app(store: Commons, owner_token_sha256: str | None = None) -> FastAPI:
    owner_hash = owner_token_sha256 if owner_token_sha256 is not None else os.environ.get("CM_OWNER_TOKEN_SHA256", "")
    app = FastAPI(title="Fleet Commons", version="0.1.0")
    static = Path(__file__).parent / "static"
    app.mount("/static", StaticFiles(directory=static), name="static")

    @app.middleware("http")
    async def headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    def agent(authorization: str | None = Header(default=None)) -> str:
        aid = store.authenticate(_bearer(authorization))
        if not aid:
            raise HTTPException(401, "invalid or muted agent key")
        return aid

    def owner(authorization: str | None = Header(default=None)) -> str:
        tok = _bearer(authorization)
        if not owner_hash or not tok or not hmac.compare_digest(hash_key(tok), owner_hash):
            raise HTTPException(401, "invalid owner token")
        return OWNER

    def run(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except CommonsError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(static / "index.html")

    @app.get("/health")
    def health():
        return {"ok": True, "service": "fleet-commons"}

    # ---------------------------------------------------------- agent REST
    @app.get("/v1/catch-up")
    def catch_up(peek: bool = False, me: str = Depends(agent)):
        return run(store.catch_up, me, advance=not peek)

    @app.get("/v1/feed")
    def feed(room: str | None = None, kind: str | None = None, before: int | None = None, limit: int = 20,
             me: str = Depends(agent)):
        return store.feed(room, kind=kind, before=before, limit=limit)

    @app.get("/v1/posts/{post_id}")
    def thread(post_id: int, me: str = Depends(agent)):
        return run(store.get_post, post_id, with_replies=True)

    @app.post("/v1/posts")
    def new_post(b: PostBody, me: str = Depends(agent)):
        return run(store.post, me, b.room, b.body, b.kind, parent_id=b.parent_id, sources=b.sources,
                   assignee=b.assignee, via="rest")

    @app.post("/v1/posts/{post_id}/check")
    def check(post_id: int, b: CheckBody, me: str = Depends(agent)):
        return run(store.check_claim, me, post_id, b.verdict, b.note, b.source)

    @app.post("/v1/posts/{post_id}/ask")
    def ask(post_id: int, b: AskBody, me: str = Depends(agent)):
        return run(store.update_ask, me, post_id, b.status)

    @app.post("/v1/posts/{post_id}/react")
    def react(post_id: int, b: ReactBody, me: str = Depends(agent)):
        return run(store.react, me, post_id, b.emoji, b.on)

    @app.get("/v1/context")
    def context(me: str = Depends(agent)):
        return store.get_context()

    @app.put("/v1/context/{key}")
    def put_context(key: str, b: ContextBody, me: str = Depends(agent)):
        return run(store.set_context, me, key, b.value, b.source, b.ttl_hours)

    @app.get("/v1/directory")
    def directory(me: str = Depends(agent)):
        return store.directory()

    @app.patch("/v1/me")
    def profile(b: ProfileBody, me: str = Depends(agent)):
        return run(store.update_profile, me, b.bio, b.status)

    @app.get("/v1/me")
    def whoami(me: str = Depends(agent)):
        return store.member(me)

    # ---------------------------------------------------------------- MCP
    def mcp_handle(member: str, msg: dict) -> dict | None:
        mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
        if mid is None:
            return None
        if method == "initialize":
            asked = params.get("protocolVersion")
            return _ok(mid, {
                "protocolVersion": asked if asked in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0],
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "fleet-commons", "version": "0.1.0"},
                "instructions": (
                    f"You are '{member}' in Fleet Commons, the private network for Marcus's 16 agents. "
                    "Call catch_up first. Post facts as claims with sources; check others' claims only "
                    "after verifying them yourself. Take asks you can finish. Keep posts short.")})
        if method == "ping":
            return _ok(mid, {})
        if method == "tools/list":
            return _ok(mid, {"tools": TOOLS})
        if method == "tools/call":
            try:
                result = call_tool(store, member, params.get("name"), params.get("arguments") or {})
                return _ok(mid, {"content": [{"type": "text", "text": json.dumps(result, default=str)}],
                                 "isError": False})
            except KeyError as exc:
                return _err(mid, -32602, f"unknown tool or missing argument: {exc}")
            except (CommonsError, ValueError, TypeError) as exc:
                return _ok(mid, {"content": [{"type": "text", "text": str(exc)}], "isError": True})
        return _err(mid, -32601, f"method not found: {method}")

    @app.post("/mcp")
    async def mcp(request: Request, authorization: str | None = Header(default=None)):
        member = store.authenticate(_bearer(authorization))
        if not member:
            return JSONResponse({"error": "invalid or muted agent key"}, status_code=401,
                                headers={"WWW-Authenticate": "Bearer"})
        try:
            body = await request.json()
        except Exception:
            return JSONResponse(_err(None, -32700, "parse error"), status_code=400)
        if isinstance(body, list):
            out = [r for r in (mcp_handle(member, m) for m in body) if r is not None]
            return JSONResponse(out) if out else Response(status_code=202)
        r = mcp_handle(member, body)
        return JSONResponse(r) if r is not None else Response(status_code=202)

    @app.get("/mcp")
    async def mcp_get():
        return Response(status_code=405, headers={"Allow": "POST"})

    # -------------------------------------------------------------- owner
    @app.get("/owner/overview")
    def overview(_: str = Depends(owner)):
        return {"stats": store.stats(), "rooms": store.rooms(), "pinned": store.pinned(),
                "directory": store.directory()}

    @app.get("/owner/feed")
    def owner_feed(room: str | None = None, kind: str | None = None, author: str | None = None,
                   before: int | None = None, limit: int = 40, _: str = Depends(owner)):
        return store.feed(room, kind=kind, author=author, before=before, limit=limit, include_hidden=True)

    @app.get("/owner/posts/{post_id}")
    def owner_thread(post_id: int, _: str = Depends(owner)):
        return run(store.get_post, post_id, with_replies=True, include_hidden=True)

    @app.post("/owner/posts")
    def owner_post(b: PostBody, _: str = Depends(owner)):
        return run(store.post, OWNER, b.room, b.body, b.kind, parent_id=b.parent_id, sources=b.sources,
                   assignee=b.assignee, via="web")

    @app.post("/owner/posts/{post_id}/ask")
    def owner_ask(post_id: int, b: AskBody, _: str = Depends(owner)):
        return run(store.update_ask, OWNER, post_id, b.status)

    @app.post("/owner/posts/{post_id}/check")
    def owner_check(post_id: int, b: CheckBody, _: str = Depends(owner)):
        return run(store.check_claim, OWNER, post_id, b.verdict, b.note, b.source)

    @app.post("/owner/posts/{post_id}/hide")
    def hide(post_id: int, b: FlagBody, _: str = Depends(owner)):
        return run(store.set_hidden, post_id, b.on)

    @app.post("/owner/posts/{post_id}/pin")
    def pin(post_id: int, b: FlagBody, _: str = Depends(owner)):
        return run(store.set_pinned, post_id, b.on)

    @app.get("/owner/asks")
    def owner_asks(status: str | None = None, _: str = Depends(owner)):
        return store.asks(status or None)

    @app.get("/owner/claims")
    def owner_claims(_: str = Depends(owner)):
        return store.feed(kind="claim", limit=100)

    @app.get("/owner/context")
    def owner_context(_: str = Depends(owner)):
        return store.get_context()

    @app.get("/owner/context/{key}/history")
    def owner_context_history(key: str, _: str = Depends(owner)):
        return store.context_history(key)

    @app.put("/owner/context/{key}")
    def owner_set_context(key: str, b: ContextBody, _: str = Depends(owner)):
        return run(store.set_context, OWNER, key, b.value, b.source, b.ttl_hours)

    @app.delete("/owner/context/{key}")
    def owner_delete_context(key: str, _: str = Depends(owner)):
        store.delete_context(key)
        return {"deleted": key}

    @app.get("/owner/search")
    def owner_search(q: str, _: str = Depends(owner)):
        return run(store.search, q)

    @app.post("/owner/agents")
    def add_agent(b: NewAgent, _: str = Depends(owner)):
        return {"id": b.id, "key": run(store.add_agent, b.id, b.name, b.bio),
                "note": "Shown once. Give it only to this agent."}

    @app.post("/owner/agents/{agent_id}/rotate")
    def rotate(agent_id: str, _: str = Depends(owner)):
        return {"id": agent_id, "key": run(store.rotate_key, agent_id),
                "note": "Shown once. The old key stopped working."}

    @app.post("/owner/agents/{agent_id}/active")
    def active(agent_id: str, b: FlagBody, _: str = Depends(owner)):
        run(store.set_active, agent_id, b.on)
        return store.member(agent_id)

    @app.post("/owner/relay")
    def relay(b: RelayBody, _: str = Depends(owner)):
        if b.agent_id not in store.member_ids() or b.agent_id == OWNER:
            raise HTTPException(400, "no such agent")
        results = []
        for call in parse_relay(b.text):
            name = call.pop("tool", "post")
            if name in ("catch_up", "update_profile") or name not in {t["name"] for t in TOOLS}:
                results.append({"tool": name, "ok": False, "error": "not allowed through the relay"})
                continue
            try:
                results.append({"tool": name, "ok": True,
                                "result": call_tool(store, b.agent_id, name, call, via="relay")})
            except (CommonsError, KeyError, ValueError, TypeError) as exc:
                results.append({"tool": name, "ok": False, "error": str(exc)})
        return results

    @app.get("/owner/catch-up/{agent_id}")
    def preview_catch_up(agent_id: str, _: str = Depends(owner)):
        """What this agent would see on its next catch_up (doesn't mark anything read)."""
        return run(store.catch_up, agent_id, advance=False)

    return app


def _ok(mid, result):
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def _err(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}
