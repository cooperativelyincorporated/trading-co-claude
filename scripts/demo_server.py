"""Local demo: simulator with made-up quotes, a few trades and pending approvals.

    python scripts/demo_server.py   ->  http://127.0.0.1:8931/dashboard  (owner token: demo-owner)

Made-up prices only. Nothing here talks to a broker.
"""

from __future__ import annotations

import sys
import tempfile
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import uvicorn  # noqa: E402

from tradingco.api import create_app  # noqa: E402
from tradingco.brokers import SimulatorBroker  # noqa: E402
from tradingco.config import Settings  # noqa: E402
from tradingco.core import ProposalIn, TradingCore, hash_key  # noqa: E402
from tradingco.fleet import seed_fleet  # noqa: E402
from tradingco.marketdata import AlwaysOpenClock, StaticMarketData  # noqa: E402
from tradingco.models import Mode  # noqa: E402


class FreshQuotes(StaticMarketData):
    """Demo quotes that never go stale."""

    def quote(self, symbol):
        from dataclasses import replace
        from datetime import datetime, timezone
        q = super().quote(symbol)
        return replace(q, at=datetime.now(timezone.utc)) if q else None


def main():
    db = Path(tempfile.mkdtemp()) / "demo.db"
    market = FreshQuotes()
    for sym, bid, ask in [("AAPL", "199.98", "200.02"), ("MSFT", "399.90", "400.10"),
                          ("NVDA", "139.95", "140.00"), ("SPY", "589.95", "590.00")]:
        market.set(sym, bid, ask)
    core = TradingCore(Settings(database_url=f"sqlite:///{db}", owner_token_sha256=hash_key("demo-owner")),
                       market, {"sim": SimulatorBroker(market)}, clock=AlwaysOpenClock())
    seed_fleet(core, db.parent / "keys.json")
    P = lambda pid, a, s, q, t=None, why="": ProposalIn(  # noqa: E731
        portfolio_id=pid, action=a, symbol=s, qty=Decimal(q), target_price=Decimal(t) if t else None, thesis=why)
    core.submit_proposal("deepseek", P("deepseek-5k", "BUY", "NVDA", "7", "150", "Trend and momentum aligned."))
    core.submit_proposal("claude", P("claude-5k", "BUY", "MSFT", "2", "425", "Cloud growth re-accelerating."))
    core.submit_proposal("grok", P("grok-3k", "BUY", "AAPL", "30", "230", "Hype"))  # too big: rejected
    market.set("NVDA", "144.95", "145.00")
    core.submit_proposal("deepseek", P("deepseek-5k", "SELL", "NVDA", "7", why="Hit first target."))
    core.set_mode("muse-3k", Mode.ASSISTED)
    core.submit_proposal("muse", P("muse-3k", "BUY", "SPY", "1", "600", "Broad market dip; small starter."))
    core.submit_proposal("muse", P("muse-3k", "BUY", "AAPL", "2", "212", "Services strength into earnings."))
    print("Demo ready: http://127.0.0.1:8931/dashboard  token: demo-owner")
    uvicorn.run(create_app(core), host="127.0.0.1", port=8931, log_level="warning")


if __name__ == "__main__":
    main()
