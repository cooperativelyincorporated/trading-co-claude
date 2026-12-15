"""Settings, read from environment variables (prefix TC_).

Live trading is locked unless TC_LIVE_UNLOCKED=true is set on the server
by the owner. Live autonomous trading needs TC_LIVE_AUTO_UNLOCKED=true too.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    database_url: str = "sqlite:///./tradingco.db"
    owner_token_sha256: str = ""
    live_unlocked: bool = False
    live_auto_unlocked: bool = False
    # Max age of a quote before entries are refused.
    max_quote_age_seconds: int = 15
    # How long an assisted proposal waits for the owner before it expires.
    approval_ttl_seconds: int = 900
    # After a submit timeout, how long to keep looking for the order at the
    # broker before concluding it never arrived (brokers can lag).
    unknown_order_grace_seconds: int = 60
    extra: dict = field(default_factory=dict)

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            database_url=os.environ.get("TC_DATABASE_URL", cls.database_url),
            owner_token_sha256=os.environ.get("TC_OWNER_TOKEN_SHA256", ""),
            live_unlocked=_bool("TC_LIVE_UNLOCKED"),
            live_auto_unlocked=_bool("TC_LIVE_AUTO_UNLOCKED"),
            max_quote_age_seconds=int(os.environ.get("TC_MAX_QUOTE_AGE_SECONDS", "15")),
            approval_ttl_seconds=int(os.environ.get("TC_APPROVAL_TTL_SECONDS", "900")),
            unknown_order_grace_seconds=int(os.environ.get("TC_UNKNOWN_ORDER_GRACE_SECONDS", "60")),
        )
