"""Wire the core together from environment settings.

TC_ALPACA_PAPER_KEY_FILE   root-only file with the Alpaca PAPER key id and secret.
                           Enables real quotes, the broker clock and the
                           alpaca_paper broker. Without it the server runs on
                           the simulator with no market data (every entry is
                           refused, which is the safe default).
TC_ALPACA_FEED             iex (default, free) or sip.
TC_ALPACA_LIVE_KEY_FILE    only read when TC_LIVE_UNLOCKED=true.
TC_STRATEGY_AGENTS         comma-separated agent ids whose market-hours strategy
                           runner should run (e.g. "claude"). Off when empty.
TC_STRATEGY_EVERY_SECONDS  how often the runner does a full pass (default 300).
TC_STOP_CHECK_SECONDS      how often it checks stops and targets in between (default 20; 0 = off).
TC_MAX_LOSS_PER_TRADE      size strategy trades so the stop loses about this much (e.g. 1).
TC_HARD_LOSS_PER_TRADE     sell any strategy position at once when it is down this much (e.g. 2).
TC_PROMOTION               on (default) / off. Daily review after the close that moves
                           portfolios with a good week from the simulator to Alpaca
                           paper, and back if they lose. Needs the paper key file.
TC_PROMOTE_MAX_CASH        largest portfolio that may move (default 5000).
TC_ALPACA_PAPER_BUDGET     total starting cash allowed on Alpaca paper (default 20000).
"""

from __future__ import annotations

import logging
import os
import threading
from decimal import Decimal

from .brokers import SimulatorBroker
from .config import Settings
from .core import TradingCore
from .marketdata import SimpleNYSEClock, StaticMarketData

log = logging.getLogger("tradingco")


def build_core(settings: Settings | None = None) -> TradingCore:
    settings = settings or Settings.from_env()
    market = StaticMarketData()
    clock = SimpleNYSEClock()
    brokers: dict = {}

    paper_file = os.environ.get("TC_ALPACA_PAPER_KEY_FILE")
    if paper_file:
        from .brokers.alpaca import AlpacaBroker, AlpacaClock, AlpacaCredentials, AlpacaMarketData

        creds = AlpacaCredentials.from_file(paper_file)
        market = AlpacaMarketData(creds, feed=os.environ.get("TC_ALPACA_FEED", "iex"))
        clock = AlpacaClock(creds)
        brokers["alpaca_paper"] = AlpacaBroker(creds, live=False)
        log.info("Alpaca paper enabled")

    live_file = os.environ.get("TC_ALPACA_LIVE_KEY_FILE")
    if settings.live_unlocked and live_file:
        from .brokers.alpaca import AlpacaBroker, AlpacaCredentials

        brokers["alpaca_live"] = AlpacaBroker(AlpacaCredentials.from_file(live_file), live=True)
        log.warning("Alpaca LIVE broker registered")

    brokers["sim"] = SimulatorBroker(market)
    return TradingCore(settings, market, brokers, clock=clock)


def start_background(core: TradingCore, every_seconds: float = 15.0) -> threading.Event:
    """Reconcile orders with brokers and let the simulator fill resting orders."""
    restored = core.restore_simulator_orders()
    if restored:
        log.info("restored %s open simulator orders after restart", restored)
    stop = threading.Event()

    def loop():
        while not stop.wait(every_seconds):
            try:
                for b in core.brokers.values():
                    if isinstance(b, SimulatorBroker):
                        b.step()
                core.reconcile()
            except Exception:  # keep running; errors are logged
                log.exception("background reconcile failed")

    threading.Thread(target=loop, name="reconciler", daemon=True).start()
    return stop


def start_strategies(core: TradingCore) -> list[threading.Event]:
    from .strategy import StrategyConfig, start_strategy_loop

    stops = []
    every = float(os.environ.get("TC_STRATEGY_EVERY_SECONDS", "300"))
    stop_every = float(os.environ.get("TC_STOP_CHECK_SECONDS", "20"))
    for agent in filter(None, (a.strip() for a in os.environ.get("TC_STRATEGY_AGENTS", "").split(","))):
        if agent not in core.agent_ids():
            log.warning("strategy agent %s does not exist; skipped", agent)
            continue
        cfg = StrategyConfig(agent_id=agent)
        if os.environ.get("TC_MAX_LOSS_PER_TRADE"):
            cfg.max_loss_per_trade = Decimal(os.environ["TC_MAX_LOSS_PER_TRADE"])
        if os.environ.get("TC_HARD_LOSS_PER_TRADE"):
            cfg.hard_loss_per_trade = Decimal(os.environ["TC_HARD_LOSS_PER_TRADE"])
        stops.append(start_strategy_loop(core, cfg, every, stop_every))
        log.info("strategy %s: max loss per trade %s, hard loss limit %s",
                 agent, cfg.max_loss_per_trade, cfg.hard_loss_per_trade)
        log.info("strategy runner started for %s every %ss (stop checks every %ss)", agent, every, stop_every)
    return stops


def start_promotion(core: TradingCore) -> threading.Event | None:
    from decimal import Decimal

    from .promotion import PromotionRules, start_promotion_loop

    if os.environ.get("TC_PROMOTION", "on").lower() in ("off", "0", "false", "no"):
        return None
    if "alpaca_paper" not in core.brokers:
        log.info("promotion review off: no Alpaca paper broker")
        return None
    rules = PromotionRules(
        max_starting_cash=Decimal(os.environ.get("TC_PROMOTE_MAX_CASH", "5000")),
        paper_budget=Decimal(os.environ.get("TC_ALPACA_PAPER_BUDGET", "20000")),
    )
    log.info("promotion review on: sim -> alpaca_paper after a good week (max cash %s, budget %s)",
             rules.max_starting_cash, rules.paper_budget)
    return start_promotion_loop(core, rules)
