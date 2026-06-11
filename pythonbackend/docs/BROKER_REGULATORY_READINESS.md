# Broker & Regulatory Readiness — Phase 1F Findings

> Date: 2026-06-11 · Audit-only — no code changed, no broker call, no LIVE enabled.
> Sources accessed 2026-06-11 (cited inline). Supersedes nothing; extends audit §5.

## Decision

**BLOCKED_BY_BROKER_CONFIRMATION** for the first supervised order.

All *rule* requirements are now confirmed and TradeKit's code posture is compatible.
What blocks is a short list of operator actions/confirmations in the Zerodha
developer console (below) — no code change is required for the first order.

---

## 1. Static IP / IP whitelist — CONFIRMED, ENFORCED

- **Mandatory since 2026-04-01** for API-based order placement (NSE/SEBI algo framework).
  Orders from unregistered IPs are **rejected**.
- Register at developers.kite.trade → Profile → **IP Whitelist**. Up to **2 IPs**
  (1 primary mandatory + 1 optional secondary). Changes allowed **once per calendar week**.
- Applies **only to order endpoints**. WebSocket market data, orderbook, positions,
  quotes work from any IP.
- Family sharing of an IP permitted (spouse, dependents).

**Operational consequence for TradeKit:**
- The production server **72.60.202.180** (VPS) has a stable public IP — suitable as
  the primary whitelist entry. **Must be confirmed registered in the dev console.**
- The local laptop has a dynamic residential IP → **order submission from the laptop
  will be rejected** (and whitelisting it is impractical at 1 change/week).
- → **The LIVE-6B CLI first supervised order must be executed on the production
  server**, not locally. Preflight-only (read-only quotes) still works from anywhere.

## 2. OAuth / 2FA / daily login — CONFIRMED

- Kite Connect login flow = OAuth-style redirect with Zerodha's 2FA (TOTP) — satisfies
  the SEBI OAuth/2FA requirement out of the box.
- **Access token expires daily at ~6:00 AM IST** (regulatory). Re-login required every
  trading day. Token also invalidated by: API logout (`DELETE /session/token`),
  Kite Web master logout, login on another Kite instance.
- Expiry appears as **`TokenException`, HTTP 403** — clear session and re-login.
- TradeKit posture: registry token flow exists (`/accounts/{id}/zerodha/exchange-token`);
  submit path validates the profile pre-submit and fails closed on invalid token
  (`MANUAL_SUBMIT_TOKEN_INVALID`). Daily re-auth is manual — acceptable for the first
  order; automation is a Phase 2+ item.

## 3. Kite `tag` — CONFIRMED SUFFICIENT for internal traceability

- Official: "optional tag to apply to an order to identify it (**alphanumeric, max 20
  chars**)". Tag **appears in the orderbook/order-history responses**.
- TradeKit's `LIVE6B<8hex>` (14 chars, alphanumeric) is **compliant** (Phase 1E).
- **Tag is NOT an exchange algo-ID.** Kite order docs contain no algo-ID parameter —
  exchange-side API-order identification is applied by the broker/exchange, not by a
  field the trader supplies. Treat tag = internal traceability only. CONFIRMED.

## 4. SEBI retail algo framework / algo registration — CONFIRMED

- Framework fully in force since **2026-04-01** (SEBI circular Feb-2025 + Sep-2025
  glide path; see audit §5 for circular links).
- **Threshold: 10 orders/second per account (client ID).**
  - **Below** threshold: no exchange strategy registration needed; standard compliance
    (static IP, market protection on MARKET/SL-M, rate limits) applies. Exchanges tag
    API orders as a distinct category — handled broker-side.
  - **Above** threshold: strategy must be **registered with the exchange through the
    broker** (audit costs, broker coordination).
- **One supervised manual CLI LIMIT order: NO algo registration required** (far below
  threshold, LIMIT order → market-protection rule not applicable).
- **Recurring manual LIVE testing: no registration** while below threshold.
- **StrategyRunner LIVE (future)**: registration NOT required if order rate stays
  below 10/sec, but a local rate guard must exist before any automated path (Phase 6).
  Confirm Zerodha's stance on self-developed personal algos at that time.

## 5. Order rate limits — CONFIRMED (per API key/account)

| Endpoint | Limit |
|---|---|
| Quote | 1 req/s |
| Historical | 3 req/s |
| Orders | **10/s, 400/min, 5,000/day**; 25 modifications max per order |
| Other endpoints | 10 req/s |

TradeKit: LIVE-6B is one order, no retry loop → no rate risk. Local rate guard
required before StrategyRunner LIVE (Phase 6 design item).

## 6. Deployment / IP policy — DERIVED REQUIREMENTS

1. Real order placement: **production server only** (static, whitelisted IP).
2. Local/laptop submit: will fail at the broker (IP rejection) — fail-closed by the
   exchange itself; an additional local env check is optional hardening (Phase 2).
3. Preflight-only and data APIs: any IP — unchanged.

---

## 7. Runbooks / checklists

### A. Zerodha developer-console checklist (one-time, before first order)
- [ ] Kite Connect app active; API key matches registry `strategyExecution` account.
- [ ] **IP Whitelist: production server IP (72.60.202.180) registered as primary.**
- [ ] Verify outbound IP from the server: `curl -s ifconfig.me` must equal the
      whitelisted value.
- [ ] Redirect URI(s) registered (already done per CLAUDE.md).
- [ ] **Rotate API secret + invalidate session** (Phase 1A exposure) → re-login →
      registry tokenStatus=VALID. (SECRETS_RUNBOOK.md)

### B. Daily token/login checklist (every trading morning, before 09:00 IST)
- [ ] Zerodha re-login via registry token flow (token died at ~6 AM).
- [ ] `GET /api/v1/broker/accounts` (with API key) → tokenStatus=VALID.
- [ ] Fyers daily login (existing flow) — unchanged.

### C. First-supervised-order checklist (run ON the production server)
- [ ] Phases 1A–1E merged & deployed; full suite green on the server.
- [ ] Credentials rotated (A5) and registry account VALID.
- [ ] `python scripts/live6b_manual_submit.py --preflight-only ...` → `go=true`,
      LTP READY/fresh, explicit `selectedProvider`.
- [ ] Kite app/web open for manual supervision; manual cancel ready.
- [ ] Exact CLI command + confirmation phrase approved by the user **at runtime**.
- [ ] `ZERODHA_MANUAL_SUBMIT_TEST_ENABLED=true` set ONLY for that shell invocation,
      unset immediately after.
- [ ] After order: verify tag `LIVE6B…` visible in Kite orderbook; cancel or let
      DAY-expire per plan; record outcome; run reconciliation check on `live_orders`.

### D. Broker support confirmation questions (only if console state is unclear)
1. Is the IP whitelist on my app active/enforced for my account right now?
2. Is any additional registration needed for low-frequency (<10/s) personal
   API orders on my own account? (Expected answer: no.)
3. Does the account have any algo-segment restriction that would reject NFO
   LIMIT orders placed via Kite Connect?

### E. SEBI/algo question list (for the StrategyRunner-LIVE phase, not now)
1. Current exchange threshold/criteria for "self-developed algo" registration.
2. Broker process + cost + timeline for strategy registration via Zerodha.
3. Daily-logout automation expectations for API sessions.

---

## 8. Blockers summary

| Blocks | Item | Owner |
|---|---|---|
| First supervised order | Server IP registered in Kite dev console (unconfirmed) | Operator |
| First supervised order | Outbound-IP == whitelisted-IP verification on server | Operator |
| First supervised order | Zerodha secret/token rotation (Phase 1A exposure) | Operator |
| First supervised order | Phases 1A–1E deployed to server + suite green there | Operator/agent |
| Recurring manual testing | HTTPS (P1-3), order-status polling (P1-4), recon wiring (P1-5) | Phases 3–4 |
| StrategyRunner LIVE | Phase 6 stack + local rate guard + broker confirmation §7E | Phase 6 |

## Sources

- Kite Connect v3 — Orders (tag spec): https://kite.trade/docs/connect/v3/orders/ (2026-06-11)
- Kite Connect v3 — User/session (token 6 AM expiry, login flow): https://kite.trade/docs/connect/v3/user/ (2026-06-11)
- Kite Connect v3 — Exceptions (rate limits, TokenException 403): https://kite.trade/docs/connect/v3/exceptions/ (2026-06-11)
- Zerodha official forum — "Preparing to comply with SEBI's retail algo rules": https://kite.trade/forum/discussion/15912/ (2026-06-11)
- Zerodha Support — "What is a static IP and how to add one": https://support.zerodha.com/category/trading-and-markets/general-kite/kite-api/articles/static-ip (2026-06-11)
- Zerodha (In The Money) — "SEBI Algo Trading Changes — April 2026": https://inthemoneybyzerodha.substack.com/p/sebi-algo-trading-changes-april-2026 (2026-06-11)
- SEBI circulars (Feb-2025 framework, Sep-2025 extension): links in PRODUCTION_READINESS_AUDIT.md §5 (2026-06-10)
