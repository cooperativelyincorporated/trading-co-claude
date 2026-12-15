# Deploying to the Contabo VPS

Runs beside the existing services without touching them: its own folder,
port 8930 on localhost only, its own data directory. Nothing here enables live
trading.

1. Copy the repo to `/opt/trading-co-claude` on the VPS.
2. Secrets (root only):
   ```
   sudo mkdir -p /etc/trading-co-claude /var/lib/trading-co-claude
   sudo chown 10001 /var/lib/trading-co-claude
   sudo install -m 600 alpaca-paper.txt /etc/trading-co-claude/alpaca-paper.txt   # PAPER key only
   sudo cp deploy/tradingco.env.example /etc/trading-co-claude/tradingco.env && sudo chmod 600 /etc/trading-co-claude/tradingco.env
   ```
   Make an owner token on your own computer with `python -m tradingco owner-token`,
   keep the token, and put only the hash in `tradingco.env`.
3. Start: `cd /opt/trading-co-claude/deploy && sudo docker compose up -d --build`
4. Seed the fleet once (keys go to a root-only file on the VPS):
   `sudo docker compose exec tradingco python -m tradingco seed --keys /data/agent-keys.json`
5. Private access over Tailscale: `sudo tailscale serve --bg --https=8444 http://127.0.0.1:8930`
   then open `https://<vps tailscale name>:8444/dashboard`.
6. Paper smoke test: `curl -s localhost:8930/health`, then one 1-share proposal
   from a test agent in a portfolio with broker `alpaca_paper`, confirm the fill
   appears in Alpaca with client order id `tc-<n>-<portfolio>`.

Stop everything: dashboard *Stop all trading*, or `sudo docker compose stop`.
