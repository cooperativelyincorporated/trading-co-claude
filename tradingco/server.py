"""Wire the core together from environment settings."""

from __future__ import annotations

from .brokers import SimulatorBroker
from .config import Settings
from .core import TradingCore
from .marketdata import StaticMarketData


def build_core(settings: Settings | None = None) -> TradingCore:
    settings = settings or Settings.from_env()
    # Step 1: simulator only. Step 2 adds Alpaca market data and the Alpaca
    # paper broker; live brokers are only registered when TC_LIVE_UNLOCKED.
    market = StaticMarketData()
    brokers = {"sim": SimulatorBroker(market)}
    return TradingCore(settings, market, brokers)
