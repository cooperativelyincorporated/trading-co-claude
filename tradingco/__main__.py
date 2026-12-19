"""Command line: python -m tradingco <command>

  seed  --keys PATH        create the 16 agents and their 48 paper portfolios
  serve [--host H] [--port P]
  owner-token              print a new owner token and the hash to put in TC_OWNER_TOKEN_SHA256
"""

from __future__ import annotations

import argparse

from .core import hash_key, new_key


def main() -> None:
    ap = argparse.ArgumentParser(prog="tradingco")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("seed")
    s.add_argument("--keys", required=True, help="where to write new agent keys (owner-only file)")
    v = sub.add_parser("serve")
    v.add_argument("--host", default="127.0.0.1")
    v.add_argument("--port", type=int, default=8930)
    sub.add_parser("owner-token")
    args = ap.parse_args()
    import logging

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    if args.cmd == "owner-token":
        token = new_key("tco")
        print("Owner token (keep private, shown once):", token)
        print("TC_OWNER_TOKEN_SHA256=" + hash_key(token))
        return

    from .server import build_core

    core = build_core()
    if args.cmd == "seed":
        from .fleet import seed_fleet

        created = seed_fleet(core, args.keys)
        print(f"Created {len(created)} new agent keys in {args.keys}. Portfolios: {len(core.portfolios_for())}")
    elif args.cmd == "serve":
        import uvicorn

        from .api import create_app
        from .server import start_background, start_promotion, start_strategies

        start_background(core)
        start_strategies(core)
        start_promotion(core)
        uvicorn.run(create_app(core), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
