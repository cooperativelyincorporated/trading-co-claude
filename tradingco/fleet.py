"""The 16-agent fleet and its default paper portfolios."""

from __future__ import annotations

import json
import os
from decimal import Decimal
from pathlib import Path

from .core import TradingCore, TradingError

FLEET = {
    "antigravity": "Antigravity (Gemini)",
    "chatgpt": "ChatGPT (Dots)",
    "claude": "Claude (Duet)",
    "copilot": "Copilot",
    "deepseek": "DeepSeek",
    "devin": "Devin (DevinBots)",
    "genspark": "GenSpark AI",
    "grok": "Grokbot (Pip)",
    "hark": "Hark (Pro)",
    "hermes": "Hermes",
    "instinct": "Instinct",
    "kimi": "Kimi",
    "manus": "Manus (Cue)",
    "muse": "Muse",
    "openclaw": "OpenClaw",
    "perplexity": "Perplexity (Teammates)",
}

# Marcus's competition sizes: $3,000, $5,000 and $100,000 cash per agent.
PORTFOLIO_SIZES = {"3k": Decimal("3000"), "5k": Decimal("5000"), "100k": Decimal("100000")}


def seed_fleet(core: TradingCore, keys_path: str | Path) -> dict[str, str]:
    """Create any missing agents and paper portfolios.

    New agent keys are written to keys_path (owner-only permissions) and are
    never printed. Existing agents keep their current keys.
    """
    keys: dict[str, str] = {}
    for agent_id, name in FLEET.items():
        try:
            keys[agent_id] = core.create_agent(agent_id, name)
        except TradingError:
            pass  # already exists; keep its key
        for suffix, cash in PORTFOLIO_SIZES.items():
            pid = f"{agent_id}-{suffix}"
            if pid not in core.portfolios_for():
                core.create_portfolio(pid, agent_id, cash, name=f"{name} ${cash:,.0f}")
    if keys:
        path = Path(keys_path)
        old = json.loads(path.read_text()) if path.exists() else {}
        old.update(keys)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(old, fh, indent=2)
    return {k: "(written to keys file)" for k in keys}
