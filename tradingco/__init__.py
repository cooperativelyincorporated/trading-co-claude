"""Trading Co: a multi-agent trading gateway.

Agents propose trades; a deterministic risk engine checks every proposal;
the portfolio's mode decides whether it runs straight away (paper auto),
waits for the owner (assisted), or is refused (live, while locked).
"""

__version__ = "0.1.0"
