# Production Runbook (Phase 4)

> Host: 72.60.202.180 (Ubuntu 24.04, `/root/TradeKit/`, pm2 ×2, nginx, ufw 22/80)
> Artifacts referenced here: `deploy/nginx-tradekit.conf`, `deploy/logrotate-tradekit`,
> `pythonbackend/scripts/backup_db.sh`. All operator-applied — nothing self-deploys.

## 1. One-time hardening sequence (apply in this order)

1. **Generate API key** (Phase 1B): `openssl rand -hex 32` →
   `TRADEKIT_API_KEY=<value>` in `/root/TradeKit/pythonbackend/.env` (chmod 600).
   Ensure `TRADEKIT_AUTH_DISABLED` is **absent** on the server.
2. **TLS** — choose one (§2), get the cert BEFORE switching nginx config.
3. **nginx**: fill placeholders in `deploy/nginx-tradekit.conf`
   (`<YOUR_DOMAIN_OR_IP>`, `<YOUR_STATIC_IP>`, `<TRADEKIT_API_KEY_VALUE>`,
   cert paths), create `/etc/nginx/.htpasswd`, apply per the file header,
   `sudo ufw allow 443`.
4. **Fyers + Zerodha OAuth redirect URIs** → update to the new `https://` URLs
   in both developer consoles AND server `.env` (`FYERS_REDIRECT_URI`). Plain
   `http://` callbacks must die with the HTTP listener (§ OAuth security).
5. **Log rotation**: `deploy/logrotate-tradekit` → `/etc/logrotate.d/tradekit`
   + `pm2 install pm2-logrotate` (settings in the file header).
6. **Backups**: cron `backup_db.sh` (line in script header). First run manually
   and verify `BACKUP OK`.
7. **Kite static IP** (Phase 1F): whitelist the server IP at developers.kite.trade;
   verify `curl -s ifconfig.me` matches.
8. **Verify** (§5 smoke tests).

## 2. TLS options (host currently has no domain)

| Option | How | Trade-off |
|---|---|---|
| **A. Domain + certbot (recommended)** | Point any cheap domain/subdomain at the IP → `sudo certbot --nginx -d <domain>` | Real trusted cert, auto-renew; needs a domain |
| B. Self-signed (interim) | `sudo openssl req -x509 -nodes -newkey rsa:2048 -days 365 -keyout /etc/ssl/private/tradekit.key -out /etc/ssl/certs/tradekit.crt -subj "/CN=72.60.202.180"` → point the two `ssl_*` lines at these | Browser warning on first visit; wire is still encrypted. Broker OAuth pages may warn — acceptable for operator-only use, NOT for anything public |

Either way: port 80 only redirects (+ ACME path). Basic-auth credentials never
travel plaintext again (closes audit P1-3).

## 3. Environment separation (single source of truth)

| Flag | Local dev | Production |
|---|---|---|
| `TRADEKIT_AUTH_DISABLED` | `true` (in local `.env`) | **NEVER set** |
| `TRADEKIT_API_KEY` | unset | set (`.env` 600) + injected by nginx |
| `ZERODHA_MANUAL_SUBMIT_TEST_ENABLED` | never persisted | only per-shell for an approved supervised order, unset after |
| `FYERS_REDIRECT_URI` | `http://127.0.0.1:8000/...` | `https://<domain-or-ip>/auth/fyers/callback` |
| Broker order submission | broker-rejected (IP not whitelisted) | server only (whitelisted static IP) |

Startup log line tells you which mode you're in (`API AUTH ACTIVE` vs
`API AUTH DISABLED`) — check it after every deploy.

## 4. Secret storage strategy

- All credentials live in exactly two gitignored, chmod-600 files:
  `pythonbackend/.env` and `pythonbackend/data/broker_registry.json`
  (+ daily `fyers-token.json`). See `SECRETS_RUNBOOK.md` (incl. rotation).
- nginx config holds the API key — `chmod 600 /etc/nginx/sites-available/tradekit`.
- Nothing else may hold secrets: no code, no logs, no UI bundle, no backups
  (DB contains no broker credentials).
- OS keychain/secrets-manager migration is a later refactor (audit §17
  SecretsStore) — not required for first supervised order.

## 5. Post-deploy smoke tests (run after every hardening change)

```bash
# TLS up, HTTP redirects
curl -sI http://<host>/ | head -1                  # → 301
curl -skI https://<host>/ | head -1                # → 200/401

# operator gate works (from a NON-allowlisted IP, no basic-auth)
curl -sk https://<host>/api/v1/strategy/status -o /dev/null -w '%{http_code}\n'   # → 401 (nginx)

# backend auth fail-closed even behind nginx (wrong key directly)
curl -s -X POST http://127.0.0.1:8000/api/v1/strategy/stop -o /dev/null -w '%{http_code}\n'   # on server → 401

# end-to-end with basic-auth (mutations work via injected key)
curl -sku <user>:<pass> https://<host>/api/v1/strategy/status | head -c 120

# backup + rotation proof
bash pythonbackend/scripts/backup_db.sh --dry-run   # → DRY-RUN OK
sudo logrotate -d /etc/logrotate.d/tradekit         # → no errors
```

## 6. Monitoring & alerting basics

- `pm2 monit` / `pm2 status` — process health; pm2 auto-restarts on crash.
- Existing observability: `/api/v1/market-data/*` health endpoints, monitor
  scripts (`scratch/monitor_*.py`), UI debug strip (FRESH/BAR#).
- Minimal external alert (recommended): uptime-checker (e.g. UptimeRobot free)
  on `https://<host>/` → email/phone when the stack is down. Backend `/`
  health JSON includes broker connection state.
- Log review: `pm2 logs trading-backend --lines 200`; grep `CRITICAL|LIVE6B|API_AUTH_REJECTED`.

## 7. Deploy workflow (unchanged, with new verify step)

```bash
ssh root@72.60.202.180
cd ~/TradeKit && git pull
pm2 restart trading-backend
# frontend changes only:
cd trading-ui && npm run build && pm2 restart trading-frontend
# verify:
pm2 status && curl -skI https://<host>/ | head -1
cd ~/TradeKit/pythonbackend && python3 -m pytest tests/ -q | tail -1   # suite green on server
```
