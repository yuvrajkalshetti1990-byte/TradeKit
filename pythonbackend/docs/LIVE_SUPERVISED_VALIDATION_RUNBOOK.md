# LIVE Supervised Real-Market Validation Runbook (M2)

> **STATUS: NOT EXECUTED.** This is a runbook only. Do not run any real
> submit/cancel/modify until each precondition below is met AND the user gives
> explicit per-step approval. StrategyRunner LIVE and UI LIVE remain NO-GO.

This runbook covers ONE supervised manual CLI order on the proven M1 path
(`scripts/live6b_manual_submit.py`), with the new runtime lifecycle layer
(poller, recovery scan, guarded boundary) observing read-only.

---

## 1. Preconditions (all must be TRUE — else NO-GO)

- [ ] **Day Open 09:15 validation clean** — engine ran through 09:15; `LIVE_TICK_0915_CONFIRMED` fired; `openReliable` correct (see Day Open memory).
- [ ] **DB clean** — `open_orders=0`, `recon_required=0`, no `UNKNOWN` live order.
- [ ] **No active live orders** — `startup_recovery_scan` logs `LIVE_RECOVERY_SCAN_CLEAN`.
- [ ] **Gates OFF** — `LIVE_SEND_CAPABILITY_IMPLEMENTED=False`; `ZERODHA_LIVE_EXECUTION_ENABLED` absent; `ZERODHA_MANUAL_SUBMIT_TEST_ENABLED` absent (set per-terminal only, never persisted).
- [ ] **Kill switch understood** — default ENGAGED (blocking). The manual CLI path is a separate, deliberately-gated test path (env + source + exact confirmation) and does NOT use the kill switch / capability constant. The kill switch gates the FUTURE generic mutation boundary only.
- [ ] **Read-only reconciliation works** — `python scripts/live_reconcile.py --report` returns cleanly; `validate_readonly_broker_access` (mock) green.
- [ ] **Poller works in mock/dry-run** — `tests/test_live_order_sync.py` + `tests/test_live_runtime_lifecycle.py` green.

## 2. Fresh token validation
- [ ] Daily Fyers login done (for market data); Zerodha strategyExecution token in broker registry is VALID (`tokenStatus=VALID`).
- [ ] `get_readonly_zerodha_creds()` returns creds; token source = `BROKER_REGISTRY(strategyExecution)`. **Never print the token.**

## 3. Static IP / IPv4 proof
- [ ] Server egress is the whitelisted static IPv4 `72.60.202.180` (Kite dev-console whitelist). Confirm `api.kite.trade` / `kite.zerodha.com` resolve+connect over IPv4 (gai.conf prefer-IPv4 fix in place). IPv6 egress → NO-GO (M1 403 cause).

## 4. Read-only orderbook/tradebook proof
- [ ] `python scripts/live_reconcile.py --report` fetches orderbook + tradebook read-only (GET only), rate-limited; maps to internal model; prints token source, no secret. No DB mutation unless `--persist`/`--mark-clean` explicitly passed.

## 5. One supervised manual order — approval process
- [ ] Operator re-confirms underlying/expiry/strike/CE-PE/side/lots/product/validity.
- [ ] Run `--preflight-only` first; require `go=true`, `selectedProvider`, `sessionState=NORMAL_OPEN`, fresh LTP, `tickAligned=true`, `fillRiskAssessment=FAR_SAFE_RESTING`, lot size 65, DB clean, no token mismatch.
- [ ] Prefer `--use-fresh-far-safe-limit --far-safe-percent 30` (M1.1 safe computed limit). Manual price requires `--allow-manual-limit-override` and must be ≤ fresh far-safe.
- [ ] Set `ZERODHA_MANUAL_SUBMIT_TEST_ENABLED=true` in THIS terminal only.
- [ ] Type the exact confirmation phrase `I_UNDERSTAND_THIS_WILL_PLACE_A_REAL_ZERODHA_ORDER`.
- [ ] **User gives explicit go for this single order.**

## 6. Post-submit poller behavior
- [ ] Capture `broker_order_id` + `live_order_id`.
- [ ] Run `python scripts/live_reconcile.py --sync <live_order_id> --poll` (bounded, read-only). Status moves only on broker-confirmed truth; fills only from tradebook (never LTP); `ACKNOWLEDGED` is NOT `FILLED`.

## 7. Partial-fill handling expectations
- [ ] If broker reports partial: `filled_qty`/`pending_qty`/`avg_fill_price` update; status `PARTIALLY_FILLED`; remaining handled per broker truth. No fabricated fills; fills deduped by `broker_trade_id` (else order_id+time+qty+price).

## 8. UNKNOWN stop rules
- [ ] On timeout / no broker_order_id / HTTP 403 / ambiguous cancel / broker read failure / rate-limited → order goes/stays `UNKNOWN` with reason. **STOP. No auto-retry. No new submit.** Reconcile read-only first.

## 9. Manual Kite verification
- [ ] Cross-check the order/position/trade in the Kite web terminal independently of the DB.

## 10. Emergency exit path
- [ ] If unexpectedly filled and exposed: square off manually in Kite (operator), then reconcile DB via official helpers (`update_live_order_status` + `insert_broker_fill`) — never raw SQL, never a fabricated SELL.

## 11. DB reconciliation closeout
- [ ] Final state: live_order terminal (FILLED/CANCELLED/REJECTED + resolution), `broker_fills` matches broker, `open_orders=0`, `recon_required=0`. Record net position.

## 12. NO-GO conditions (any one ⇒ abort)
- Day Open 09:15 not validated · DB not clean · active/UNKNOWN/recon order present · gates not OFF · token invalid/mismatch · IPv6 egress · preflight not `FAR_SAFE_RESTING` · read-only reconciliation failing · operator approval not given.

---

**After M2:** still blocked before StrategyRunner LIVE — wire the guarded mutation boundary to a real (capability-gated) Zerodha send adapter, wire the poller/reconciliation loop to run on a schedule, fill-based P&L into the trade lifecycle, then a separate StrategyRunner-LIVE readiness gate.

---

## ADDENDUM (M2 runtime-layer additions)

> **NOT EXECUTED. REAL ORDER NOT APPROVED BY THIS RUNBOOK. THE USER MUST APPROVE
> THE EXACT COMMAND BEFORE ANY ORDER.** Items below describe expected behavior of
> the now-implemented (but disabled/fail-closed) runtime layer.

### A0. StrategyRunner LIVE is NOT part of M2
M2 validates ONE supervised **manual CLI** order only. StrategyRunner LIVE stays
NO-GO: `evaluate_live_readiness().strategyRunnerLiveAllowed` must be `false`
(it requires the capability backstop constant implemented + env on + kill switch
disengaged — none of which M2 changes). `ExecutionService` routes StrategyRunner
PAPER entries/exits unchanged; its LIVE branch is dormant and readiness-gated.

### A. Readiness gate (run first, expect NO-GO until M2 day)
`evaluate_live_readiness(...)` (app/services/live_readiness.py) must be run and
inspected. It DEFAULTS NO-GO. Confirm `strategyRunnerLiveAllowed=false`,
`manualCliAllowed=true` only when DB clean, and read `blockers[]`. The manual M2
order is the CLI path, NOT StrategyRunner LIVE.

### B. Exact command placeholder (DO NOT RUN without per-step approval)
```
# Preflight only (no order):
ZERODHA_MANUAL_SUBMIT_TEST_ENABLED=true \
  python scripts/live6b_manual_submit.py --preflight-only \
  --underlying NIFTY --expiry <YYYY-MM-DD> --strike <K> --option-type CE \
  --side BUY --lots 1 --use-fresh-far-safe-limit --far-safe-percent 30 \
  --product MIS --validity DAY
# Real submit (ONLY after explicit user go + typed confirmation phrase):
#   add: <remove --preflight-only>  and type I_UNDERSTAND_THIS_WILL_PLACE_A_REAL_ZERODHA_ORDER
```
Env is per-terminal only; never persist `ZERODHA_MANUAL_SUBMIT_TEST_ENABLED`.

### C. Reconciliation expected behavior
- Startup: `LIVE_RECOVERY_SCAN_CLEAN` on a clean DB; in-flight orders logged + new-submit blocked.
- Scheduled loop (`reconciliation_loop`) stays OFF unless `LIVE_LIFECYCLE_RUNTIME_ENABLED=true`; read-only; bounded; rate-limited.
- `--sync <live_order_id> --poll` moves status only on broker-confirmed truth; fills only from tradebook; deduped; `ACKNOWLEDGED ≠ FILLED`.

### D. Evidence to capture
- Readiness JSON (`liveReady/strategyRunnerLiveAllowed/blockers/evidence`).
- Preflight JSON (`go`, `selectedProvider`, `sessionState`, far-safe limit, tick alignment).
- `broker_order_id` + `live_order_id`; poller status transitions; tradebook fill rows.
- Kite web-terminal screenshot of the order/trade.
- Final DB state (live_order terminal, broker_fills, open_orders=0).
- Gross P&L from `live_trade_gross_pnl` (broker fills only).

### E. Stop rules (HARD)
- Any UNKNOWN → STOP, reconcile read-only, no auto-retry, no new submit.
- Any guard block (kill switch / rate-limit / submit-gate / duplicate) → STOP, investigate.
- IPv6 egress detected → STOP (M1 403 cause).
- Preflight not `FAR_SAFE_RESTING` → STOP.
- Any uncertainty in cancel/fill → mark RECONCILIATION_REQUIRED, flatten manually in Kite, no further orders that day.
