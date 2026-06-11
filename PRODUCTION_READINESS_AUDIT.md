# TradeKit Production-Readiness Audit — Actual-Account Trading

> Date: 2026-06-10 · Branch: `local-300` (uncommitted working tree included)
> Mode: AUDIT ONLY — no code changed, no LIVE enabled, no orders placed, no broker calls made.
> Evidence basis: codebase reads + full test-suite run + official web sources (cited inline).

---

## 1. Executive Summary

TradeKit's PAPER chain is mature and protected (Sessions 8–19 fixes hold). The LIVE-6B
manual-submit path is genuinely well-gated (triple gate, CLI-only, LIMIT-BUY-only, 1 lot,
state machine with validated transitions, emergency file on DB-after-broker failure,
fail-closed multi-provider LTP preflight). The market-data fallback (FYERS → Zerodha → Dhan)
is read-only, transparent (`selectedProvider` / `providerAttempts`), and fail-closed.

However, the platform is **NO-GO for any real order today** because:

1. **Secrets are one `git add -A` away from being committed** — `pythonbackend/data/broker_registry.json`
   holds plaintext Zerodha `apiKey`, `apiSecret`, `accessToken` and is **not gitignored**.
2. **The backend API has zero authentication** and is exposed publicly on `http://72.60.202.180`
   (plain HTTP). Anyone can start/stop the engine, mutate broker-registry routing/accounts,
   and reset MTM.
3. **`PUT /api/v1/strategy/config` accepts `executionMode: "LIVE"`** — an unauthenticated HTTP
   call can flip the runner into LIVE mode, bypassing the broker-registry LIVE block. No send
   path exists today, but this violates the "no accidental LIVE path" decision rule.
4. **The safety-net test suite is not trustworthy in full-suite runs**: 64 LIVE-path tests
   error out without executing (async fixture misconfiguration), and 3 safety tests fail —
   two of them are false positives / ordering-dependent, which means the automated
   no-broker-call proof is currently unreliable.
5. **SEBI's retail algo framework is fully in force since 2026-04-01** — static-IP whitelisting,
   exchange algo-ID tagging via the broker, OAuth 2FA, and daily session reset are now
   regulatory requirements that TradeKit has not yet addressed.

---

## 2. Production-Readiness Verdict

| Surface | Verdict | Basis |
|---|---|---|
| PAPER trading | **READY** (with known limitations documented in CLAUDE.md) | 374 tests pass; ownership chains proven Sessions 8–19 |
| LIVE-6B dry-run | **READY-WITH-CAVEATS** | Adapter hard-gated; but its test files are in the 64-error group → not continuously proven |
| LIVE-6B preflight-only | **READY** | Read-only, fail-closed, no DB writes, no confirmation needed; orchestrator transparent |
| First manual LIVE test (one CLI order) | **NO-GO** | P0 items below (secrets, suite trust, tag, token-source policy) |
| StrategyRunner LIVE | **NO-GO — far** | No execution manager, no fill lifecycle, no reconciliation runtime, no order-status polling |
| UI LIVE controls | **NO-GO — intentionally absent** | Correct; must stay absent until backend proven |

## 3. GO/NO-GO Decision

### **NO-GO** for any real order submission.

Decision-rule scoring:

| Rule | Status |
|---|---|
| All P0 items zero | ❌ 5 open P0s (§4) |
| LTP proof READY/fresh | ✅ mechanism proven fail-closed (market closed at audit time → correctly NOT READY) |
| DB mutation controlled/proven | ✅ live_orders state machine + validated transitions + WAL |
| Broker token source correct | ⚠️ quote fallback fixed to registry (LIVE-6B-P1D); submit still uses env vars — two sources |
| Order path CLI-only/gated | ✅ triple-gated, not importable from runtime paths |
| Failure handling fail-closed | ✅ for LIVE-6B & LTP; ❌ for API surface (unauthenticated mutation = fail-open) |
| No accidental StrategyRunner/UI LIVE path | ❌ `executionMode: LIVE` settable via unauthenticated config PUT |

---

## 4. Top Blockers (P0 — before ANY real order)

| # | Blocker | Evidence | Fix |
|---|---|---|---|
| P0-1 | `broker_registry.json` plaintext secrets, NOT gitignored, mode 644 | `git check-ignore` covers only `.env` + `fyers-token.json`; file is untracked `??` in `git status` | Add to `.gitignore` immediately; `chmod 600`; **rotate the Zerodha access token + API secret** (file has been readable/copyable); move secrets to env or OS keychain |
| P0-2 | Backend API fully unauthenticated, exposed on public IP over HTTP | `main.py` has only CORSMiddleware; CLAUDE.md: ufw opens 80 → nginx → :8000; CORS list includes `http://72.60.202.180` | Add auth (at minimum API-key header middleware + nginx basic-auth/IP allowlist); HTTPS before any broker-credential flow over the wire |
| P0-3 | `executionMode: "LIVE"` reachable via `PUT /api/v1/strategy/config` | `strategy_routes.py:248` → `StrategyConfig.from_dict` → `config.py:541` sets `execution_mode="LIVE"`; broker-registry `update_routing()` blocks LIVE but this path bypasses it | Reject/strip `executionMode` in the config route; single mode authority = broker registry |
| P0-4 | Test suite not a valid safety net in full runs: **64 errors, 3 failures** | `pytest tests/ -q` → 3 failed, 374 passed, 64 errors. Errors: async fixtures unhandled (pytest 9 strict asyncio) in `test_live_reconciliation` (19), `test_zerodha_dry_run` (17), `test_live_order_ownership` (12), `test_live_shadow` (7), `test_zerodha_live_adapter_dry_run` (6), `test_live_squareoff` (3) | Fix fixtures (`pytest_asyncio.fixture` / `asyncio_mode=auto`); the LIVE safety proofs must actually execute and be green before first order |
| P0-5 | Safety tests unreliable: `test_strategy_runner_not_imported` passes alone, **fails in full suite** (sys.modules contamination from earlier tests); `test_no_ltp_in_fill_source` fails on the word "ltp" in a comment; `test_zerodha_resolver_master_backed` fails because a real master file now exists (environment-dependent) | verified by isolated vs suite runs | Make greps comment-insensitive and assertion-precise; isolate sys.modules check; point resolver test at a temp dir |

### P1 — before recurring manual LIVE testing

| # | Finding | Evidence |
|---|---|---|
| P1-1 | **Token-source divergence**: LIVE-6B submit uses env `ZERODHA_API_KEY`/`ZERODHA_ACCESS_TOKEN`; quote fallback + readiness use the Broker Registry account. The known VALID-vs-TOKEN_MISSING issue is **fixed for the quote path** (LIVE-6B-P1D, `option_ltp.py:489-516` uses `get_zerodha_instrument_refresh_creds()`), but submit can still run with a *different* account/token than the one the preflight proved | `live6b_manual_submit.py:63-70` vs `option_ltp.py:500` |
| P1-2 | **No `tag` on the real Kite order payload**: LIVE-6B submit form (`zerodha_live_adapter.py:788-797`) omits `tag`, while the dry-run builder includes it (`_build_payload` line 219). Loses broker-side traceability/idempotency reference, and weakens SEBI algo-tagging posture | code read |
| P1-3 | No HTTPS on the production host (HTTP-only nginx) — token exchange + OAuth callbacks traverse plaintext | CLAUDE.md prod section; CORS list |
| P1-4 | No order-status polling / fill confirmation after ACKNOWLEDGED — operator must watch Kite manually. Acceptable for the single first test (documented), not for repetition | `ZerodhaSendCapableAdapter.get_order_status` hard-disabled |
| P1-5 | Reconciliation is library-only: `live_reconciliation.py` / `live_squareoff.py` exist but are wired to **no route, no scheduler, no startup hook** (grep across `app/routes/ main.py` = zero hits). Submit-side blocking on `RECONCILIATION_REQUIRED` state exists and works, but nothing ever *runs* a reconciliation to clear it | grep evidence |

### P2 — before StrategyRunner LIVE

- ExecutionManager/ExecutionService layer does not exist; runner → `get_broker_adapter()` → PaperExecutionAdapter only; `place_order` raises `NotImplementedError` (correct for now).
- No fill lifecycle (`broker_fills` table exists; no writer in any runtime path).
- No restart reconciliation against broker order book / positions.
- No broker-level kill switch (PAPER MTM ACCOUNT kill switch exists and is correct for PAPER).
- SEBI compliance build-out (§5): static IP, algo registration through Zerodha, order tagging, daily session re-auth handling.
- Single-account assumption throughout LIVE-6B (NIFTY lot hardcode 65 — must come from instrument master per expiry cycle; lot-size changes happen).

### P3 / P4 (deploy hardening / polish)

- No log rotation, no alerting, no backup/restore plan for `strategy_data.db` (WAL is on — good).
- FYERS `-99` not specifically classified (generic PROVIDER_ERROR catch — acceptable but opaque).
- Stale docstring: `run_ltp_preflight` says "FYERS → DHAN → ZERODHA"; actual `PROVIDER_PRIORITY` is FYERS → ZERODHA → DHAN (`option_ltp.py:616`).
- `AccountSummary.fetchLiveTrades` hardcoded NIFTY (known, documented).
- `save_operational_event()` invalid-kwargs bug (known, frozen file).

---

## 5. Compliance & Broker Findings (PART A)

> Sources accessed 2026-06-10.

**SEBI retail algo framework — APPLIES NOW (fully in force since 2026-04-01):**
- Circular SEBI/HO/MIRSD/MIRSD-PoD/P/CIR/2025/13 (Feb 04, 2025), "Safer participation of retail
  investors in Algorithmic trading" — [sebi.gov.in circular](https://www.sebi.gov.in/legal/circulars/feb-2025/safer-participation-of-retail-investors-in-algorithmic-trading_91614.html)
- Timeline extension + glide path (Sep 2025) — [sebi.gov.in extension](https://www.sebi.gov.in/legal/circulars/sep-2025/extension-of-timeline-for-implementation-of-sebi-circular-dated-february-04-2025-on-safer-participation-of-retail-investors-in-algorithmic-trading-_96979.html)
- Key obligations relevant to TradeKit (personal-use, self-developed algo via broker API):
  - All API orders routed through the broker carry **exchange-assigned algo identifiers** (broker implements; you must use the broker's registered API product and supply order tags as required).
  - **Whitelisted static IP** for API access; **OAuth-based 2FA**; **daily session logout** before next pre-open.
  - Self-developed algos above the exchange order-rate threshold require **registration through the broker** (threshold set by exchanges; verify current value with Zerodha — secondary sources cite an orders-per-second trigger).
  - Brokers are principals; risk-based monitoring of API traffic is on them — expect Zerodha-side enforcement (rejections) if unregistered/over-threshold.
- **Gap**: TradeKit has none of: static-IP deployment policy, algo registration, broker-mandated tagging convention, daily re-auth automation for Zerodha. → P2 (blocker for recurring/automated LIVE, not for one supervised manual CLI test — but confirm Zerodha's current personal-API stance before even the first order).
- Secondary (marked): [sahi.com summary](https://www.sahi.com/blogs/sebi-algo-trading-rules-2026-what-every-retail-trader-must-know-before-april), [upstox news](https://upstox.com/news/market-news/financial-regulations/sebi-extends-timeline-for-retail-algo-trading-framework-sets-glide-path-for-brokers/article-182285/).

**Zerodha Kite Connect v3 — [kite.trade docs](https://kite.trade/docs/connect/v3/exceptions/):**
- Rate limits: quote 1 req/s; historical 3 req/s; orders & other endpoints 10 req/s.
- Order ceilings: ~400/min hard cap, ~5,000 orders/day per API key (per docs fetch); 25 modifications/order max.
- Token: session invalidated on logout/expiry/concurrent login → `TokenException` (HTTP 403); daily re-login required.
- TradeKit posture: LIVE-6B is one order — no rate risk. No retry on submit (good — no duplicate risk). Token expiry handled fail-closed (`validate_zerodha_profile` before submit, kite.quote exception → PROVIDER_ERROR).

**FYERS API v3** (community/official posts — secondary): ~10 req/s, 200/min, 100k/day. TradeKit already serializes history via `_history_semaphore` and handles 429 with bounded retry — adequate. Sources: [FYERS rate-limit thread](https://fyers.in/community/api-algo-trading-bihtdkgq/post/rate-limit---v3-U6UAB9DjULwdnae), [FYERS API](https://fyers.in/products/api).

**DhanHQ**: provider scaffold is honestly `NOT_IMPLEMENTED` (no network call, transparent status). Research deferred until implementation is scheduled — LATER.

---

## 6. Architecture Ownership Findings (PART B)

| # | Chain | Owner module | DB mutation | Broker call | Status |
|---|---|---|---|---|---|
| 1 | Strategy PAPER entry | `strategy_runner` → `entry_engine` → `db/models` | `trades` | none | **PROVEN** (Sessions 8–19, 374 green tests) |
| 2 | Strategy PAPER exit | `_execute_exit` → `close_trade` (+`strike.banked`, S17) | `trades` | none | **PROVEN** |
| 3/4 | Manual PAPER entry/exit | `manual_trade_routes` | `manual_trades` | none | **PROVEN** (isolated from auto P&L) |
| 5/6 | QTP PAPER entry/exit | QTP popup → manual routes; strikes from saved config (S19) | `manual_trades` | none | **PROVEN** |
| 7 | LIVE-6B dry-run | `ZerodhaLiveExecutionAdapter` (dry_run mandatory; `dry_run=False` raises) | `live_order_events` only | **none** (no SDK import) | **PARTIAL** — sound design; its tests are in the 64-error group → not continuously proven |
| 8 | LIVE-6B preflight-only | `run_ltp_preflight` → `option_ltp` orchestrator | **none** | read-only quotes | **PROVEN** (fail-closed; `--preflight-only` needs no confirm/creds) |
| 9 | LIVE-6B manual submit | `submit_manual_test_limit_order` (CLI-only) | `live_orders` + `live_order_events` state machine | exactly one Kite POST | **PARTIAL** — gates excellent; missing `tag`; env-token divergence; never exercised real |
| 10 | Future Strategy LIVE | `ZerodhaSendCapableAdapter` — double hard gate (`LIVE_SEND_CAPABILITY_IMPLEMENTED=False` source constant + env) | none | none | **NOT_IMPLEMENTED** (correct) — but see P0-3 mode-flip footgun |
| 11 | Market-data quote | `fyers_model.fetch_quotes` → tick loop; LTP fallback orchestrator | `market_data` KV | read-only | **PROVEN** |
| 12 | Historical data | `data_engine` → `fyers_model` (semaphore-serialized) | candle snapshots | read-only | **PROVEN** |
| 13 | P&L / MTM | `trade_state` / MTM scopes (S18 semantics) | `trades`, `strike_state` | none | **PROVEN** (PAPER) |
| 14 | Square-off | PAPER: MTM squareoff (S18). LIVE: `live_squareoff.py` unwired | trades | none | PAPER **PROVEN** / LIVE **NOT_IMPLEMENTED** |
| 15 | Reconciliation | `live_reconciliation.py` library + `live_reconciliation_state` blocking in submit | recon tables | none wired | **PARTIAL** — blocking works, nothing ever reconciles |
| 16 | UI action path | Next.js → REST only; no LIVE controls anywhere in UI | via routes | none | **PROVEN** for PAPER; no UI LIVE path exists (good) |

**Mandatory checks:**
- StrategyRunner → broker APIs directly: **PASS by code read** (`strategy_runner.py` imports only `get_broker_adapter`, `FyersMarketDataAdapter`, `PaperExecutionAdapter`); the automated guard test is unreliable in suite runs (P0-5).
- PAPER/LIVE boundary explicit: **PASS** at adapter layer; **FAIL** at config layer (P0-3 dual mode ownership: registry blocks LIVE, strategy config doesn't).
- No broker path reachable from UI: **PASS** (LIVE-6B importable only from the script; registry routes mask secrets via `to_public()`).
- No LTP-as-fill in LIVE: **PASS** (no LIVE fill path exists at all; preflight LTP used only for far-safe limit proposal, explicitly "NOT a trading decision").
- No DB open trade without broker confirmation: **PASS** (live_orders only reach SUBMITTED after broker `order_id`; ambiguity → UNKNOWN + RECONCILIATION_REQUIRED).
- No silent execution-broker fallback: **PASS** (`ZERODHA_WRONG_BROKER` rejection; quote fallback never feeds execution symbols — Zerodha tradingsymbol never passed to FYERS and vice versa, `option_ltp.py:453,592`).

---

## 7. LIVE Execution Readiness (PART C)

**What is genuinely good** (keep):
- Triple gate (env + source + exact confirmation phrase), CLI-only, BUY-LIMIT-MIS-DAY-1-lot-NIFTY-only.
- live_orders state machine with `validate_live_order_transition`; CREATED→SUBMITTING→SUBMITTED→ACKNOWLEDGED; ambiguity → UNKNOWN + `RECONCILIATION_REQUIRED` (fail-closed).
- Duplicate-submit prevention: blocking-state scan **plus** non-terminal broker_order_id scan before submit.
- DB-write-failure-after-broker-success → CRITICAL log + emergency file (DATA_DIR, /tmp fallback) with operator instruction; **no secrets in the emergency payload** (verified: raw_request has no token fields).
- Cancel path: source check (MANUAL_TEST_ONLY only), status check (SUBMITTED/ACKNOWLEDGED only), ambiguity → UNKNOWN.
- No automatic retry anywhere on the submit/cancel network path (ambiguity is surfaced, not retried — correct).

**Gaps** (beyond §4): no idempotency reference sent to broker (client_order_id generated but not transmitted — Kite supports only `tag`); no post-ACK lifecycle (no polling, no fills, no tradebook reconciliation); `NIFTY_LOT_SIZE_FOR_MANUAL_TEST=65` hardcoded as the *expected* lot (mismatch fails closed — good — but must track master on lot-size revisions); restart recovery for an in-flight order = manual only.

**Known issue verdict (tokenStatus=VALID vs TOKEN_MISSING):** root cause was the quote
fallback reading the module-level `zerodha-token.json` token while the registry account was
validated separately. **Fixed** — `fetch_option_ltp_zerodha` now uses
`get_zerodha_instrument_refresh_creds()` (registry, VALID-preferred, EXPIRED/INVALID excluded)
via `build_readonly_kite_instance()` with no module-state mutation. **Residual**: submit path
still takes env-var creds → the preflight may prove LTP with account A while submit uses
token B. Unify on the registry account designated `strategyExecution` (P1-1).

---

## 8. Market-Data Findings (PART D)

- Provider order FYERS → ZERODHA → DHAN enforced in `PROVIDER_PRIORITY` with do-not-change comment; every response carries `selectedProvider`, `providerAttempts[]`, `source` — full transparency. Each attempt carries only its own provider's symbol.
- Fail-closed `_is_go`: READY + fresh + positive LTP + providerSymbol + far-safe limit + tick-aligned, else BLOCKED. Market-closed is never fresh (`_LIVE_SESSION_STATES = {NORMAL_OPEN}`); a diagnostic quote is attempted when closed but only into warnings.
- Token checks fail closed per provider (FYERS `_access_token`/instance; Zerodha registry creds).
- Symbol separation: FYERS symbol built by `build_fyers_symbol`; Zerodha tradingsymbol from master-backed resolver. No cross-contamination found.
- False-READY risks: none found in the orchestrator. Residual: freshness is "observed now during NORMAL_OPEN", not exchange-timestamp based — a frozen upstream serving stale LTP during open hours would still read fresh (P2: compare exchange `last_trade_time` when available).
- `-99` and other FYERS codes: generic PROVIDER_ERROR with code in `freshnessReason`/warnings — adequate, not classified (P3).
- Dhan: honest NOT_IMPLEMENTED.

## 9. Risk-Control Findings (PART E — delta only; PAPER controls reused as proven per CLAUDE.md)

- New `strategy_row_risk_controls` (PAPER-only, rupee SL/TGT vs floating_pnl): **LIVE guard is fail-closed** — `execution_mode=="LIVE"` skips evaluation entirely and `close_strategy_trade_by_id` returns `ROW_RISK_LIVE_UNSUPPORTED` with no DB mutation. Correct pattern.
- MTM scopes (ACCOUNT kill switch / STRATEGY / MANUAL) per Session 18 — proven, unchanged.
- Stale-data entry blocking, duplicate-entry, restart rehydration, timed-entry 7s window, 09:15 provisional anchor — all per Sessions 12–19, reused as proven.
- Gap: none of the PAPER risk controls have LIVE equivalents yet (expected at this phase).

## 10. Security Findings (PART G)

| Sev | Finding | Evidence | Required before real submit? |
|---|---|---|---|
| **CRITICAL** | Plaintext broker secrets in `data/broker_registry.json`, not gitignored, 644 | §4 P0-1 | **YES** + rotate exposed Zerodha token/secret |
| **CRITICAL** | No auth on any backend endpoint; public exposure on port 80 | §4 P0-2 | **YES** |
| **HIGH** | Unauthenticated LIVE-mode flip via config PUT | §4 P0-3 | **YES** |
| **HIGH** | No TLS on production host | P1-3 | before recurring tests / any server-side creds |
| **MEDIUM** | `.env` contains broker keys (gitignored, 600 — OK) but `load`/`update` mutates module globals at runtime via API-adjacent code paths | `app/config.py:63-68` | P2 |
| **MEDIUM** | OAuth redirect URIs over HTTP on public IP | CLAUDE.md prod section | P2 |
| **LOW** | Registry module itself is disciplined: `to_public()` masks (last-4 only), "never logs credentials" enforced in code; LIVE-6B logs no secrets; emergency file has no secrets | code read | — |
| **LOW** | Static IP / IP-allowlist not configured (also a SEBI requirement) | §5 | P2 |

## 11. Performance / Reliability (PART H — brief; PAPER runtime proven in production use)

- Known-good: history semaphore + 429 bounded retry; quote 1Hz with cache bypass (within FYERS 10/s); WAL mode on; pm2 supervision.
- Watch items (P3): `kite.quote()` and Kite HTTP calls in LIVE-6B use sync `httpx.Client`/KiteConnect inside async functions (blocking the loop — fine for a CLI script, must not be copied into the engine); frontend polling stack (2s/3s/5s × panels) is chatty but bounded; no log rotation configured; `security-master.json` is 44 MB loaded from disk.
- No memory-growth or lock-contention evidence collected in this audit (would need runtime profiling — not in scope).

## 12. Failure-Mode Matrix (PART I — LIVE-6B scope)

| Failure | Behavior in code | Fail direction | Evidence |
|---|---|---|---|
| Token expired | `validate_zerodha_profile` → MANUAL_SUBMIT_TOKEN_INVALID (pre-submit) | closed | adapter L727-734 |
| Broker timeout / network error | order → UNKNOWN + RECONCILIATION_REQUIRED, operator told to check Kite | closed | L864-878 |
| order_id returned, DB write fails | CRITICAL log + emergency file + MANUAL_SUBMIT_DB_CRITICAL | closed (operator) | L912-930 |
| Broker rejects (HTTP≠200 / no order_id) | UNKNOWN + reconciliationRequired | closed | L886-896 |
| Partial fill | **no handling** — no fill lifecycle exists | n/a | gap (P2) |
| Cancel ambiguous | UNKNOWN + RECONCILIATION_REQUIRED | closed | L1074-1085 |
| Market data stale/closed | preflight NO-GO (LTP_STALE / LTP_MARKET_CLOSED) | closed | option_ltp |
| Wrong symbol | master-backed resolver raises; SYMBOL_NOT_FOUND | closed | resolver |
| Wrong lot size | MANUAL_SUBMIT_LOT_SIZE_MISMATCH | closed | L713-716 |
| Wrong tick | MANUAL_SUBMIT_BAD_TICK / LTP_TICK_NOT_ALIGNED | closed | L719-724 |
| Duplicate submit | ACTIVE_ORDER_EXISTS double-check | closed | L750-764 |
| Engine restart mid-order | submit blocked by RECONCILIATION_REQUIRED/open-order scan; no auto-recovery | closed-ish (manual) | L743-756 |
| DB locked | submit-side: DB_CREATE_FAILED before broker call (safe); post-broker: emergency file | closed | L839-842 |
| Rate limit exceeded | one order only; no retry loop | n/a now | design |
| Manual square-off needed | **outside system** — operator uses Kite directly (documented in emergency instruction) | manual | by design |

## 13. DB / Reconciliation (PART F)

- live tables (`live_orders`, `live_order_events`, `broker_fills`, `live_reconciliation_*`) — idempotent DDL, transition validation, additive column migration helper. Writers: LIVE-6B + dry-run adapter only. `broker_fills` has **no runtime writer** (correct — no fills yet).
- `manual_trades` vs `trades` separation intact. New `strategy_row_risk_controls` additive, trade_id-keyed UNIQUE.
- Preflight writes **nothing** (verified docstring + code path). Background engine writes `market_data` KV + candles + strike_state → DB file hash will change from harmless background writes — use table-scoped comparisons, not whole-file hashes, for evidence.
- Gaps: no backup/restore runbook, no retention plan, no migration framework (manual additive only) — P3.

## 14. UX / Messages (PART J — delta)

- LIVE-6B CLI output is operator-grade: GO/NO-GO with reason codes, cancel instruction echoed after submit, RECONCILIATION REQUIRED surfaced. Good.
- Reason codes are machine-style (`LTP_NOT_FRESH`, `MANUAL_SUBMIT_BROKER_AMBIGUOUS`) — fine for CLI operator (you), would need plain-English mapping before any UI exposure (P3/Phase 7).
- PAPER UI honesty rules (STALE/DEGRADED banners, HALTED vs STOPPED) — already proven, unchanged.

## 15. Testing Gaps (PART K)

- Current: 374 passing (PAPER core strong: parity, MTM, manual, replay, LTP preflight, raw capture, row risk).
- **Broken**: 64 errors = the entire LIVE test surface (reconciliation, dry-run, ownership, shadow, squareoff) silently not executing — fix is infra (async fixtures), not product.
- **Unreliable**: 3 safety greps (ordering/environment/comment-text sensitive).
- Missing categories: failure-injection on `update_live_order_status` mid-submit; emergency-file content assertion (no secrets); registry-vs-env token-source consistency test; config-route `executionMode` rejection test (after P0-3 fix); end-to-end mocked Kite submit+cancel happy/ambiguous paths exist but don't run (in error group).
- No CI. Recommend: green suite + the safety set as a pre-LIVE checklist gate, run twice (full suite + isolated safety set) to defeat ordering effects.

## 16. Deployment / Operations (PART L)

- Exists: pm2 ×2, nginx, ufw (22/80), start scripts, monitor scripts (snapshot/signals/pnl), market-data health endpoint, broker readiness endpoint (`get_readiness()`), holiday/session observability (SM3A).
- Missing (P2/P3): HTTPS, auth, log rotation, alerting (nothing pages you), DB backup, restart runbook for in-flight LIVE order, market-open/close checklists as docs, env separation (prod uses same code+config layout), static-IP egress policy (SEBI).

## 17. Refactoring Roadmap (PART M — recommend only)

| Refactor | Problem | Priority | Needed before |
|---|---|---|---|
| **Single execution-mode authority** | registry routing + StrategyConfig both own mode; config wins silently | **P0** | first real order |
| **SecretsStore** (env/keychain; registry holds refs only) | plaintext at rest | **P0** | first real order |
| **API AuthN layer** (API key middleware + nginx allowlist) | open mutation surface | **P0** | first real order |
| **TokenProvider service** (one validated Zerodha credential source for quote+submit+readiness) | env vs registry divergence | P1 | recurring tests |
| **OrderStateMachine extraction** (state sets + transitions already exist in live_models — formalize, reuse in future ExecutionService) | logic spread across adapter + db layer | P2 | StrategyRunner LIVE |
| **ExecutionService boundary** (Strategy/Manual/QTP → ExecutionService → adapter) | runner currently binds paper adapter directly | P2 | StrategyRunner LIVE |
| **ReconciliationService + scheduler** (wire existing library, add order-status polling) | library unwired | P2 | StrategyRunner LIVE |
| **Error taxonomy + message mapper** (machine code → trader English) | CLI-grade codes only | P3 | UI LIVE |
| MarketDataProvider/SymbolResolver abstractions | already largely in place (orchestrator, resolvers) — formalize interfaces only | P4 | later |

## 18. Implementation Plan (phases — approval required before any code)

- **Phase 0** (this report) — done.
- **Phase 1 — before first manual LIVE test**: gitignore+rotate+600 broker_registry.json; API auth + nginx allowlist; reject `executionMode` in config route; fix async-fixture infra so LIVE tests run; harden the 3 safety tests; add `tag` to LIVE-6B payload; unify token source (or explicitly document env-token as the deliberate operator override and assert registry-account match); confirm Zerodha/SEBI personal-API requirements for one manual order.
- **Phase 2 — preflight/runtime hardening**: exchange-timestamp freshness; FYERS error-code classification; preflight↔submit same-account assertion.
- **Phase 3 — reconciliation & order state**: wire ReconciliationService + status polling; restart recovery for in-flight orders; fill lifecycle into `broker_fills`.
- **Phase 4 — security/deploy**: HTTPS, secrets store, log rotation, backups, alerting, static IP, env separation.
- **Phase 5 — performance/observability**: async broker HTTP, structured LIVE telemetry, dashboards.
- **Phase 6 — StrategyRunner LIVE prep**: ExecutionService, RiskGate, broker kill switch, positions reconciliation, partial fills, lot-size-from-master, SEBI algo registration.
- **Phase 7 — UI LIVE controls**: only after Phase 6 proven; message mapper; explicit UI confirmation gates.

## 19. Approval Checklist Before Any Coding

- [ ] User approves Phase 1 scope (each item individually approvable)
- [ ] No frozen files in Phase 1 scope except: none required (config route + tests + gitignore + adapter payload tag — `strategy_routes.py` is not frozen; `zerodha_live_adapter.py` is LIVE-class → Class C workflow with planner gate)
- [ ] Zerodha credentials rotated after P0-1 remediation
- [ ] Re-run full suite + isolated safety set → both green
- [ ] Re-run this audit's §3 decision table → all ✅ before scheduling the first manual order

---

*Audit performed read-only. No code, config, DB, or broker state was modified. `ZERODHA_MANUAL_SUBMIT_TEST_ENABLED` was not set; no submit/cancel/preflight network call was executed against any broker order API.*
