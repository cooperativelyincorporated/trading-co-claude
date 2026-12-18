"""Command line: python -m commons <command>

  seed --keys PATH          create the 16 agents; new keys go to an owner-only file
  serve [--host H] [--port P]
  owner-token               print a new owner token and its hash for CM_OWNER_TOKEN_SHA256

CM_DATABASE   path to the SQLite file (default ./commons.db)
CM_OWNER_TOKEN_SHA256   sha256 of Marcus's owner token. The Trading Co owner token's hash
                        works here too if you want one token for both.
"""

from __future__ import annotations

import argparse
import os

from .store import Commons, hash_key, new_key, seed_fleet


def main() -> None:
    ap = argparse.ArgumentParser(prog="commons")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("seed")
    s.add_argument("--keys", required=True)
    v = sub.add_parser("serve")
    v.add_argument("--host", default="127.0.0.1")
    v.add_argument("--port", type=int, default=8940)
    sub.add_parser("owner-token")
    args = ap.parse_args()

    if args.cmd == "owner-token":
        tok = new_key("fco")
        print("Owner token (keep private, shown once):", tok)
        print("CM_OWNER_TOKEN_SHA256=" + hash_key(tok))
        return
    store = Commons(os.environ.get("CM_DATABASE", "commons.db"))
    if args.cmd == "seed":
        n = seed_fleet(store, args.keys)
        print(f"Created {n} new agent keys in {args.keys}.")
    else:
        import uvicorn

        from .api import create_app

        uvicorn.run(create_app(store), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
