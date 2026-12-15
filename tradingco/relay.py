"""Relay inbox for chat-only agents.

The owner pastes an agent's reply (any text containing one or more JSON
proposal blocks). Each block is checked and submitted as that agent, through
the same risk engine and mode rules as every other route.
"""

from __future__ import annotations

import json

FIELD_ALIASES = {"reason": "thesis", "rationale": "thesis", "ticker": "symbol", "quantity": "qty",
                 "shares": "qty", "target": "target_price", "stop": "stop_price", "side": "action"}
ALLOWED = {"portfolio_id", "action", "symbol", "qty", "order_type", "limit_price", "target_price",
           "stop_price", "confidence", "thesis", "idempotency_key", "agent_id"}


def extract_blocks(text: str) -> list[dict]:
    """Every top-level JSON object in the text that looks like a proposal."""
    dec = json.JSONDecoder()
    out, i = [], 0
    while True:
        i = text.find("{", i)
        if i < 0:
            return out
        try:
            obj, end = dec.raw_decode(text, i)
        except json.JSONDecodeError:
            i += 1
            continue
        if isinstance(obj, dict) and ("action" in obj or "side" in obj):
            out.append(normalize(obj))
        i = end


def normalize(obj: dict) -> dict:
    clean = {}
    for k, v in obj.items():
        k = FIELD_ALIASES.get(k.lower(), k.lower())
        if k in ALLOWED and v is not None:
            clean[k] = v
    if "action" in clean:
        clean["action"] = str(clean["action"]).upper()
    if "order_type" in clean:
        clean["order_type"] = str(clean["order_type"]).lower()
    return clean
