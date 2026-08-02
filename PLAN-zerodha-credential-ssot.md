# PLAN — Zerodha credential SSOT (Broker Registry as the only runtime authority)

> Owner: Yuvi · Drafted 2026-08-01 · Status: **awaiting sign-off, no code written**
> Classification: **Class C** — broker auth + LIVE execution adjacency. Planner →
> approval gate → Code → Test → Audit. Small diff, high blast domain.
> Backend files: 4 · Frontend files: **0** · Frozen files (§16a): **0**

---

## 0. Principle

> One authoritative place per piece of configuration. The UI is a view/editor of
> the backend model, never a second store that has to be synchronised.

This plan does **not** build a sync mechanism. Sync between two stores keeps the
divergence bug alive and adds machinery to manage it. It removes the store that
should not exist **on the runtime path**, so divergence becomes unrepresentable.

---

## 1. Current state — verified, not assumed

Two independent stores hold a Zerodha `apiKey` / `apiSecret`.

### Store A — Broker Registry (`pythonbackend/data/broker_registry.json`)

Per-account record: `apiKey`, `apiSecret`, `accessToken`, `tokenRef`,
`tokenStatus`, `lastValidatedAt`, `profile`, `roles{marketData, historicalData,
strategyExecution, qtpExecution, manualExecution}`, `enabled`.

Consumers — everything that matters:

| Consumer | Path |
|---|---|
| Order place / cancel | `adapters/zerodha_live_adapter.py` |
| Reconciliation (read-only) | `adapters/zerodha_readonly.py` |
| Capability probe → `liveReady` | Broker Capability Authority |
| Quote fallback | `models/zerodha_model.fetch_market_price` |
| **Login URL (the one the UI calls)** | `services/broker_registry.zerodha_login_url:541` |
| **Token exchange** | `routes/broker_account_routes.py:134` |

`zerodha_model.py:7` already declares this the single source of truth.

### Store B — `.env` → `app/config.py` globals

`ZERODHA_API_KEY` / `ZERODHA_API_SECRET`, read at `config.py:44-45`, written by
`update_env_file()` (`config.py:60`, which **does** persist to `.env` — an earlier
verbal claim of mine that it did not was wrong).

Runtime consumers — exactly two, both legacy:

| Consumer | Note |
|---|---|
| `routes/auth_routes.py:112` → `zerodha_model.get_login_url()` | builds a Kite login URL from the **env** key |
| `routes/auth_routes.py:248-249` → `/auth/credentials` `Zerodha` branch | writes env keys that no authoritative reader consumes |

**Frontend usage of Store B for Zerodha: none.** `services/broker.ts:67,69` call
only the account-scoped registry routes. `TradingSettingsModal` has zero Zerodha
references — it posts Fyers keys only. Both Store B entry points are reachable by
direct HTTP and nothing else.

### Store B also has two LEGITIMATE consumers — these are NOT in scope

| Consumer | Behaviour | Why it stays |
|---|---|---|
| `scripts/refresh_zerodha_instruments.py:219` | documented precedence: ENV → registry fallback (`get_zerodha_instrument_refresh_creds`) | Already registry-aware. Env is a deliberate operator override for a CLI tool. |
| `scripts/live6b_manual_submit.py:73-74` | env only | Places **real** orders behind `ZERODHA_MANUAL_SUBMIT_TEST_ENABLED=true` + a confirm phrase. Env-only isolation is correct — a real-order test script must never silently inherit production registry creds. |

Both read `os.getenv` **directly**, never `app.config`. So removing the
`app/config.py` globals does not touch them. This decoupling is what makes the
plan safe; it was verified, not assumed.

---

## 2. The failure this prevents

Kite's token exchange checksums `SHA256(api_key + request_token + api_secret)`.

Given `.env` key **B** and registry account key **A**:

1. `GET /auth/zerodha/login` → OAuth URL built with **B**
2. Operator authenticates → Kite issues a `request_token` scoped to app **B**
3. Exchange runs through the registry → checksummed with **A**'s secret
4. **Either** checksum rejection, **or** it stores a token that is later sent as
   `Authorization: token A:<B's token>` → **403 on `/orders`, `/trades`,
   `/portfolio/positions`**

Step 4's 403 triad is precisely the LIVE-17 condition that makes
`zerodhaConnected` (`liveReady`) false while `zerodhaLoginSessionValid` stays
true — the amber **"logged in but trading not authorized"** chip. A key mismatch
would present as a **permissions** problem and send the operator to the Kite
console instead of to the mismatched key.

Likelihood today: low (the UI never writes Store B). Cost when it happens: an
operator debugging the wrong system during market hours.

---

## 3. Change set

### 3.1 Remove the divergent login path
- `routes/auth_routes.py:110-113` — delete `GET /auth/zerodha/login`.
  **Decision needed** (§7 Q1): hard-remove vs `308` → the account-scoped route.
  Hard-remove matches the "never keep deprecated endpoints alive" rule; a redirect
  needs an `account_id` it does not have, so a redirect is not actually
  constructible. **Recommendation: hard-remove.**
- `models/zerodha_model.py:36-40` — delete `get_login_url()` and the now-unused
  `from app.config import ZERODHA_API_KEY` (line 17). Its only caller is the route
  above. `fetch_market_price` / `build_readonly_kite_instance` are untouched.

### 3.2 Close the write path
- `routes/auth_routes.py:246-249` — remove the `elif broker == "Zerodha"` branch.
  Falls through to the existing `Invalid broker name` 400. **Improve the message**
  to name Broker Routing, so an operator hitting the old endpoint is redirected
  rather than confused. Fyers branch unchanged.

### 3.3 Remove the dead globals
- `config.py:44-45` — delete `ZERODHA_API_KEY` / `ZERODHA_API_SECRET`.
- `config.py:82-86` — drop both from the `update_env_file` global-reload block.
  Fyers lines unchanged; the function itself is unchanged.
- `.env` — **leave the two lines in place** if the operator uses the CLI scripts
  (they read them via `os.getenv`). Removing them would silently break
  `live6b_manual_submit.py`. **Decision needed** (§7 Q2).

### 3.4 Explicitly NOT changed
Order placement, cancel, reconciliation, capability evaluation, `liveReady`,
`/auth/status` response shape (including `zerodhaLegacyTokenPresent`), the OAuth
**callback** (`/auth/zerodha/callback` — it mints the opaque `callback_id` the
registry exchange consumes; shared, not duplicated), Fyers auth end-to-end, both
CLI scripts, all frontend files, `broker_registry.json` schema.

---

## 4. Files

| File | Change | Class |
|---|---|---|
| `app/routes/auth_routes.py` | remove login route + Zerodha credentials branch | C |
| `app/models/zerodha_model.py` | remove `get_login_url` + config import | C |
| `app/config.py` | remove two globals + two reload lines | B |
| `pythonbackend/.env` | pending Q2 | — |
| **frontend** | **none** | — |

---

## 5. Risk register

| # | Risk | Likelihood | Mitigation |
|---|---|---|---|
| R1 | An operator/bookmark/runbook calls `GET /auth/zerodha/login` | Low | Grepped: no frontend caller, no script, no doc. 404 after removal is honest. Verify nginx has no rewrite. |
| R2 | Removing config globals breaks a CLI script | **Verified nil** | Both use `os.getenv` directly; neither imports these names from `app.config`. |
| R3 | A test asserts on the removed symbols | Medium | `tests/test_refresh_zerodha_instruments.py` and `test_live6b_manual_submit.py` `monkeypatch.setenv` — that patches the **environment**, not `app.config`, so they pass unchanged. **Confirm by running the suite, not by reading.** |
| R4 | `/auth/credentials` returns 400 for a caller we missed | Low | Only known caller sends `Fyers`. Message will name the correct location. |
| R5 | Someone re-adds an env read later | Medium | Leave a comment at both removal sites stating the registry is authoritative and why. |
| R6 | `.env` keys removed while CLI scripts still need them | Medium | Q2 — default is to leave them. |

---

## 6. Verification

1. `cd pythonbackend && python -m pytest tests/` — full suite, not a subset. R3 is
   the reason.
2. Grep proof: zero runtime references to `ZERODHA_API_KEY` / `ZERODHA_API_SECRET`
   under `app/` (`scripts/` retains them by design).
3. `cd trading-ui && npx tsc --noEmit && npm run lint` — expect no delta (no
   frontend file changes).
4. **Live-path smoke, market closed, PAPER, no positions:**
   - `GET /auth/status` → response shape identical, `zerodhaConnected` unchanged.
   - Settings → Broker Routing → save an `apiKey`/`apiSecret` on a Zerodha account
     → `GET /accounts/{id}/zerodha/login-url` returns a URL built from **that**
     key (check `apiKeyMasked` matches what was saved).
   - Complete the OAuth round trip → exchange succeeds → `tokenStatus=VALID`.
   - Confirm the navbar Zerodha chip resolves green (or amber with the API-permission
     tooltip — **not** red).
5. `GET /auth/zerodha/login` → 404.
6. Confirm no order/cancel code path was touched: `git diff` over
   `adapters/zerodha_live_adapter.py` must be empty.

**Do not run step 4 during market hours.** Per `deploy.sh` step 0, a restart
between 09:15–15:30 IST is refused for good reason.

---

## 7. Open questions — answer before implementation

**Q1. `/auth/zerodha/login`: hard-remove, or keep returning a 410 with a pointer?**
Recommendation: hard-remove. A redirect is not constructible (no `account_id`), and
"never keep deprecated endpoints alive" is your rule. A 410 with a message is the
middle option if you want a breadcrumb for six months.

**Q2. Keep `ZERODHA_API_KEY` / `ZERODHA_API_SECRET` in `.env`?**
Recommendation: **keep**, and add a comment marking them CLI-only. Do you actually
use `refresh_zerodha_instruments.py` or `live6b_manual_submit.py`? If neither, they
can go and the cleanup is total.

**Q3. Should `refresh_zerodha_instruments.py` flip its precedence to registry-first?**
Out of scope as written. Its ENV-first order is documented and deliberate, but it
*is* a second place a Zerodha key can come from. Flag it as a follow-up rather than
smuggling it into this change.

**Q4. Secrets at rest — separate track.** `broker_registry.json` stores `apiSecret`
and `accessToken` in plaintext. This plan does not change that, but consolidating
makes it the single file worth protecting. Worth confirming it is gitignored and
mode-0600 on the production box. **Not in this plan's scope — raise separately.**
