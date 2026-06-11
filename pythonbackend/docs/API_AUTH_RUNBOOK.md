# API Auth Runbook (Phase 1B)

> Closes audit P0-2 (backend mutation surface publicly writable).
> Middleware: `app/middleware/api_auth.py`, registered in `main.py` before CORS.

## Policy

| Request | Auth required |
|---|---|
| POST / PUT / PATCH / DELETE — **any** path | YES (`X-API-Key`) — no exceptions |
| Any method under `/api/v1/broker` (registry, routing, readiness, dry-run) | YES |
| GET/HEAD elsewhere (table-snapshot, status, mtm summary, manual-trades list, auth status, OAuth login/callback flow, `/` health) | no — read-only public |
| OPTIONS (CORS preflight) | no |

Fail-closed: if `TRADEKIT_API_KEY` is **not** set and the dev bypass is **not**
set, every protected request returns 401. Missing configuration never means
open access.

## Environment variables

| Var | Meaning |
|---|---|
| `TRADEKIT_API_KEY` | Shared secret expected in the `X-API-Key` header. Generate: `openssl rand -hex 32`. Store only in `pythonbackend/.env` (mode 600) and nginx config. |
| `TRADEKIT_AUTH_DISABLED=true` | Explicit LOCAL-DEV-ONLY bypass. Logged loudly at startup. NEVER set on a publicly reachable host. |

## Local development

Add to `pythonbackend/.env` (gitignored, mode 600):

```
TRADEKIT_AUTH_DISABLED=true
```

The browser UI cannot hold the API key (a JS bundle is public), so local use
relies on this explicit flag. The startup log prints a warning so the mode is
always visible.

## Production deployment (72.60.202.180)

The key must NOT be put in the frontend bundle. Recommended layered setup:

1. **Generate a key** on the server: `openssl rand -hex 32` →
   `TRADEKIT_API_KEY=...` in `/root/TradeKit/pythonbackend/.env` (chmod 600),
   then `pm2 restart trading-backend`.
2. **nginx injects the key server-side** for proxied API traffic, gated by an
   operator credential (basic-auth) and/or IP allowlist:

```nginx
# /etc/nginx/... — inside the server block
satisfy any;                       # allow EITHER allowlisted IP OR basic-auth
allow <YOUR_STATIC_IP>;            # IP allowlist (also a SEBI requirement)
deny  all;
auth_basic           "TradeKit";
auth_basic_user_file /etc/nginx/.htpasswd;   # htpasswd -c ... <user>

location /api/ {
    proxy_pass http://127.0.0.1:8000;
    proxy_set_header X-API-Key "<TRADEKIT_API_KEY value>";
}
location /auth/ {
    proxy_pass http://127.0.0.1:8000;
    proxy_set_header X-API-Key "<TRADEKIT_API_KEY value>";
}
```

   Result: a human must pass basic-auth/IP-allowlist to reach the UI or API;
   nginx then injects the key; direct backend access on :8000 (already blocked
   by ufw) would still require the key — defense in depth.
3. **HTTPS** is still missing (audit P1-3) — basic-auth credentials over plain
   HTTP are interceptable. Scheduled for Phase 4. Until then the IP allowlist
   is the stronger of the two gates; prefer it.
4. Verify after deploy:
   - `curl -X POST http://<host>/api/v1/strategy/stop` → **401**
   - same via browser (after basic-auth) → works
   - startup log shows `API AUTH ACTIVE`.

## Explicitly public (read-only) routes — by design

`GET /` (health), `GET /api/v1/strategy/table-snapshot|status|config|...`,
`GET /api/v1/manual-trades`, `GET /api/v1/mtm/summary`,
`GET /api/v1/market-data/*`, `GET /auth/status`, `GET /auth/fyers/token-status`,
and the OAuth GET flow (`/auth/*/login`, `/auth/*/callback`, `/auth/exchange` —
the redirect from the broker cannot carry a custom header; the one-time
auth code in the query string is the credential there).

None of these mutate state or return unmasked secrets (broker registry GETs,
which return account structure, are protected).
