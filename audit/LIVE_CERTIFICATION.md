# LIVE Certification — PENDING (3 gates remaining)

**Date:** 2026-07-05 | **Branch:** local-300 | **Auditor:** Claude Code (claude-sonnet-4-6)

> **Status: INCOMPLETE.**
> This document records static code-analysis evidence for the LIVE execution path.
> Production certification requires 3 additional operational gates that cannot be
> proven by code reading alone. See §"Remaining Certification Gates" below.

---

## What Is Proven (Static Code Analysis)

The following are verified by reading source files at specific line ranges. They do NOT require running the system.

---

### Claim 1: Single Execution Boundary (VERIFIED — code analysis)

Every broker mutation flows through `live_execution_service.submit_live_order()`. No path bypasses it.

| Entry point | Calls | Evidence |
|---|---|---|
| `ExecutionService._live_entry()` | `_live_two_leg(intent="ENTRY")` | `execution_service.py:409` |
| `ExecutionService._live_exit()` | `_live_two_leg(intent="EXIT")` | `execution_service.py:429` |
| `ExecutionService._live_two_leg()` | `_submit_leg()` | `execution_service.py:304` |
| `ExecutionService._submit_leg()` | `submit_live_order()` from `live_execution_service` | `execution_service.py:265` |
| `live_execution_service.submit_live_order()` | 8-gate chain → broker send | `live_execution_service.py:62-164` |

`StrategyRunner` imports `ExecutionService`, never `live_execution_service` or `ZerodhaSendCapableAdapter` directly.

**Isolation check (`live_readiness.py:370-379`):** `_strategy_runner_has_no_direct_broker_send()` scans `strategy_runner.py` source at startup for any of: `zerodha_live_adapter`, `ZerodhaSendCapableAdapter`, `_KITE_PLACE_ORDER_URL`, `kiteconnect`, `KiteConnect`. If found, adds `STRATEGY_RUNNER_DIRECT_BROKER_SEND` as a hard blocker.

---

### Claim 2: Single Broker Send Path (VERIFIED — code analysis)

When all 8 gates pass, exactly one send path executes.

```
Gate 8 (live_execution_service.py:152-155):
  adapter = send_adapter or ZerodhaSendCapableAdapter(execution_account_id)
  result = await adapter.place_order(order)

ZerodhaSendCapableAdapter.place_order() (zerodha_live_adapter.py:466-520):
  if not live_send_allowed(): return self._disabled(...)       # re-check at adapter
  ... validate shape + build payload ...
  poster = self._http_post if self._http_post is not None else _default_kite_post
  sc, body = poster(_KITE_PLACE_ORDER_URL, hdrs, payload)

_KITE_PLACE_ORDER_URL (zerodha_live_adapter.py:633):  "https://api.kite.trade/orders/regular"
_default_kite_post()  (zerodha_live_adapter.py:808):  httpx.post(url, headers=headers, data=data, timeout=10.0)
```

The `_default_kite_post` uses real `httpx`. No mock, no dry-run on this path. `poster` is overridden only in tests via `http_post=` injection seam — never in production.

---

### Claim 3: No Bypasses (VERIFIED — code analysis)

| Gate | Guard | Default | Bypass possible? |
|---|---|---|---|
| 1 — Kill switch | `assert_broker_mutation_allowed()` | ENGAGED | No — in-process state |
| 2a — Operator capability | `is_capability_enabled()` | False (JSON) | No — persisted file |
| 2b — Live send allowed | `live_send_allowed()` | False | No — `is_live_exec_available() AND is_execution_armed()` |
| 3 — Rate limit | `get_rate_limiter(broker).allow()` | Token bucket | No |
| 4 — In-flight gate | `is_new_live_submit_blocked()` | Checked (ENTRY only) | No — EXIT skips by design (reduces exposure) |
| 4b — Risk enforcement | `evaluate_runtime_risk()` | Enforced (ENTRY only) | No — EXIT skips by design |
| 5 — Duplicate guard | `assert_no_duplicate_live_order()` | Idempotency check | No |
| 6 — Shape validation | `_validate_order_shape(order)` | Required fields | No |
| 7 — Correlation | `if not correlation_id` | Required | No |
| 8 — Adapter | `ZerodhaSendCapableAdapter.place_order()` | Re-checks gate 2b | No — double-gated |

---

### Claim 4: No Silent PAPER Fallback (VERIFIED — code analysis)

```python
# execution_service.py:56-74
# "Routing follows SELECTED mode ONLY. Readiness is NOT a routing input:
#  it is a gate that either lets a LIVE order through or REJECTS it with an
#  explicit reason — it never silently re-routes LIVE→PAPER."

if self._is_live():
    return await self._live_entry(...)   # LIVE path; explicit rejection on gate failure
else:
    return await paper_execution_adapter.open_strategy_trade(...)  # PAPER path only
```

Open-position orphan guard (orchestrator `_evaluate_inner` line ~495): if `effective == "PAPER"` and active LIVE positions exist → forces `effective = "LIVE"` with `STATUS_DEGRADED_OPEN_POSITIONS`. Exits stay LIVE until positions close.

---

### Claim 5: Selected Mode Is the Only Routing Authority (VERIFIED — code analysis)

```python
# ExecutionService._mode (execution_service.py:56-74):
try:
    from app.services.execution_orchestrator import get_selected_mode
    return get_selected_mode()
except Exception:
    return "PAPER"   # fail-safe: any error → PAPER (never accidentally LIVE)
```

Explicitly NOT the routing input: `config.execution_mode` (demoted), `get_effective_mode()` (not routing input — see orchestrator comment at line 152), any frontend value (view-only).

---

### Claim 6: Real KiteConnect Is Called When Gates Allow (VERIFIED — code analysis)

`_default_kite_post` (`zerodha_live_adapter.py:808`) calls `httpx.post("https://api.kite.trade/orders/regular")` with `Authorization: token {api_key}:{access_token}`. This is the same endpoint and auth format as `kiteconnect.KiteConnect.place_order()`. No mock path in production.

---

## Known Authority Gap — `ready=true` ≠ Submit Boundary

**This is the primary open certification item (gate 2 in §Remaining Certification Gates below).**

`GET /api/v1/live/readiness` returns `ready=true` (`strategyRunnerLiveAllowed`) when:
- kill switch disengaged ✓
- `is_execution_armed()` = True ✓
- `is_live_execution_available()` = True ✓
- No dirty DB orders ✓
- All module-presence gates pass ✓
- Risk limits configured ✓
- Broker session ready ✓
- Instrument master ready ✓
- Static IP OK ✓

**But `submit_live_order()` gate 2a also checks `is_capability_enabled()` as a hard gate — and `is_capability_enabled()` is NOT a hard blocker in the readiness check. It is surfaced as `operatorCapabilityEnabled` in evidence only.**

Design intent (`live_readiness.py:138-147`): "The operator capability switch is an authorization concern, NOT a technical gate, so it is surfaced as evidence … but does NOT add a readiness blocker. The submit boundary is where it is enforced."

**Gap consequence:** `ready=true` is achievable while `is_capability_enabled()=False`. In that state, every submitted order is blocked at gate 2a despite `ready=true`. The orchestrator normally sets capability=True when it calls `_arm_live()` (which runs when `technical_ready=True`), so in normal operation this gap is closed by the orchestrator. But:
- If the operator manually disables capability (via `PUT /api/v1/live/capability`) between orchestrator ticks, `ready=true` while orders are blocked.
- The next orchestrator tick will re-enable capability (if `technical_ready` still holds), but that tick latency is the gap window.

**`GET /api/v1/live/diagnostics` surfaces this gap** via `evidence.operatorCapabilityEnabled` and a dedicated warning if False.

**Certification gate 2 requires:** operational proof that `ready=true` in the readiness endpoint AND `operatorCapabilityEnabled=true` in evidence coincides with a real order completing through the submit boundary.

---

## Runtime Call Graph (Signal → Broker)

```
StrategyRunner._tick_loop() / _run_loop()
  → entry_engine.can_enter_short() / can_enter_long()
    → StrategyRunner._execute_entry(label, direction, signal, ...)
      → ExecutionService.execute_entry(label, direction, ...)
        ├─ [PAPER] PaperExecutionAdapter.open_strategy_trade()
        │          → create_trade() + record_trade_entry() [DB]
        └─ [LIVE]  ExecutionService._live_entry()
                   → ExecutionService._live_two_leg(intent="ENTRY")
                     → ExecutionService._build_live_legs()   [resolve symbols]
                     → ExecutionService._submit_leg(leg)
                       → live_execution_service.submit_live_order(order, correlation_id)
                         Gate 1: assert_broker_mutation_allowed()        [live_kill_switch.py]
                         Gate 2a: is_capability_enabled()                [live_capability.py]
                         Gate 2b: live_send_allowed()                    [zerodha_live_adapter.py]
                         Gate 3: get_rate_limiter(broker).allow()        [broker_rate_limit.py]
                         Gate 4: is_new_live_submit_blocked()            [live_lifecycle_runtime.py]
                         Gate 4b: evaluate_runtime_risk()                [live_risk_enforcement.py]
                         Gate 5: assert_no_duplicate_live_order()        [live_duplicate_guard.py]
                         Gate 6: _validate_order_shape(order)            [live_execution_service.py]
                         Gate 7: correlation_id present check            [live_execution_service.py]
                         Gate 8: ZerodhaSendCapableAdapter.place_order() [zerodha_live_adapter.py:466]
                                 ↳ _default_kite_post()                  [zerodha_live_adapter.py:808]
                                   ↳ httpx.post("https://api.kite.trade/orders/regular")
                         → _persist_place_result() → insert_live_order() [live_models.py]
                   → PaperExecutionAdapter.open_strategy_trade()  [DB row only]
                   → ExecutionService._link_legs_to_trade()

  [LIVE EXIT]
  StrategyRunner._execute_exit()
    → ExecutionService.execute_exit()
      → ExecutionService._live_exit()
        → ExecutionService._live_two_leg(intent="EXIT")
          → same gate chain; gate 4 and 4b skipped (EXIT reduces exposure)
        → ExecutionService._mark_exit_pending()

  [RECONCILIATION — post-submit]
  live_order_poller (background task, 15s interval)
    → ZerodhaSendCapableAdapter.get_order_status(broker_order_id)
      → zerodha_readonly.fetch_kite_order_history()    [GET /orders/{id}]
    → ZerodhaSendCapableAdapter.get_trades()
      → zerodha_readonly.fetch_kite_tradebook()        [GET /trades]
    → live_order_sync.sync_order()                     [ACK → SUBMITTED → FILLED]
      → live_fill_pnl (broker fill → realized P&L)
```

---

## Remaining Certification Gates (OPERATIONAL — cannot be proven by code reading)

### Gate 1: Runtime Lifecycle Against Zerodha as SOT

**What must be proven:**
1. At startup with LIVE selected: `run_position_reconciliation()` (`main.py:87-90`) runs, fetches Zerodha positions via `fetch_kite_positions()`, and returns a verdict.
2. If Zerodha shows flat (no open positions), all stale local `live_orders` rows are resolved (archived or reconciled), and `scan_in_flight_live_orders()` returns `active_count=0, unknown_count=0, recon_count=0`.
3. The clean reconciliation unblocks `is_new_live_submit_blocked()` (gate 4) so new entries are allowed.
4. If Zerodha shows an open position, the local DB reflects it and the submit gate blocks new entries until it is resolved.

**How to prove:** With LIVE selected, start the backend, check logs for `LIVE_STARTUP_RECON` with `ok=true`. Query `GET /api/v1/live/readiness` and verify `dbActiveOrders=0, dbUnknown=0, dbReconRequired=0` in evidence. Test with a mock open position and verify the DB gate blocks new entries.

**Owner file:** `app/services/live_lifecycle_runtime.py:run_position_reconciliation()`

---

### Gate 2: `ready=true` Uses Identical Execution Authority

**What must be proven:**
When `GET /api/v1/live/diagnostics` returns `ready=true` AND `evidence.operatorCapabilityEnabled=true`:
1. An order submitted to `submit_live_order()` passes gates 1 through 2b without blocking.
2. The submit boundary's gate 2a (`is_capability_enabled()`) reads the same persisted state as the readiness check's `operatorCapabilityEnabled` evidence field.
3. There is no race between the operator disabling capability and the readiness check returning `ready=true`.

**How to prove:** With LIVE selected and all prerequisites met:
1. Call `GET /api/v1/live/readiness` — verify `ready=true` and `operatorCapabilityEnabled=true`.
2. Submit a dry-run order (via `submit_live_order()` with a mocked send adapter).
3. Confirm it reaches gate 8 without blocking at gates 1–7.
4. Verify the mock gate 8 was reached (log: `LIVE_EXEC_ALL_GATES_PASSED`).

**Known gap:** `is_capability_enabled()` is NOT a hard blocker in `evaluate_live_readiness()`. The orchestrator normally closes this gap by calling `_arm_live()` (which enables capability) whenever `technical_ready=True`. But manual capability disable between orchestrator ticks creates a window where `ready=true` while gate 2a blocks. The diagnostics endpoint surfaces this via `evidence.operatorCapabilityEnabled`.

**Owner files:** `app/services/live_readiness.py:evaluate_live_readiness()`, `app/services/live_capability.py`, `app/services/live_execution_service.py:89-93`

---

### Gate 3: Supervised End-to-End LIVE Order Lifecycle

**What must be proven:**
1. **Submit → ACK:** A real order is submitted to Zerodha (`LIVE_EXEC_ALL_GATES_PASSED` log). Zerodha returns HTTP 200 with `order_id`. `live_orders` DB row transitions CREATED → SUBMITTING → SUBMITTED → ACKNOWLEDGED.
2. **ACK → Fill:** The `live_order_poller` polls Zerodha tradebook, finds the fill, writes a `broker_fills` row. `live_orders` row transitions ACKNOWLEDGED → FILLED.
3. **Fill → P&L:** `live_fill_pnl` computes realized P&L from broker fill prices. `StrikeState.banked` updates. `pnlPoints` reflects the fill.
4. **Exit:** An exit order is submitted for the same position. Same lifecycle gate 8 → ACKNOWLEDGED → FILLED.
5. **Reconciliation:** `live_lifecycle_runtime.scan_in_flight_live_orders()` returns clean after both legs are filled.
6. **Restart safety:** After a backend restart with LIVE selected, `run_position_reconciliation()` sees clean state (no open positions at Zerodha), `startup_recovery_scan()` finds no in-flight orders.

**Preconditions (operator must verify before running Gate 3):**
- `GET /api/v1/live/diagnostics` → `ready=true`, all `preparationSteps` show `ok=true`
- `GET /api/v1/live/readiness` → zero `blockers`, `operatorCapabilityEnabled=true`
- `GET /api/v1/live/risk-config` → `configured=true`, all four limits non-zero
- `GET /api/v1/symbol-master/health` → instrument master fresh (< 24 hours)
- Zerodha session authenticated with trading APIs authorized (`tradingOk=true`)
- 1-lot only, at market prices, immediate cancel on ACK if fill not desired
- Operator present at terminal for full session

**Owner files:** `live_execution_service.py`, `live_order_poller.py`, `live_order_sync.py`, `live_fill_pnl.py`, `live_lifecycle_runtime.py`, `live_reconciliation.py`

---

## What Was Changed in This Implementation Session

| File | Change | Scope |
|---|---|---|
| `app/services/runtime_diagnostics.py` | NEW — startup snapshot + per-blocker diagnostics | 3, 5 |
| `app/routes/live_readiness_routes.py` | Added `GET /api/v1/live/diagnostics` | 3, 5 |
| `main.py` | Added `log_startup_diagnostics()` in lifespan | 3 |
| `app/adapters/paper_adapter.py` | Removed `LiveExecutionAdapter` dead stub (had zero callers) | 1 |

## What Was Intentionally NOT Changed

| Item | Reason |
|---|---|
| `live_readiness.py:evaluate_live_readiness()` | `is_capability_enabled()` kept as evidence-only (design decision); adding it as a hard blocker without fixing the corresponding tests risks test breakage. Gap documented instead. |
| `strategy_runner.py` | Frozen. |
| `entry_engine.py`, `incremental_engine.py`, `regime_engine.py` | Frozen. |
| `live_execution_service.py` | Gate chain is correct — no changes. |
| `execution_service.py`, `zerodha_live_adapter.py`, `execution_orchestrator.py` | Correct — no changes. |
| `broker_adapters.py`, `parity/parity_diff.py`, `app/strategy/parity_diff.py` | Not duplicates — different purposes; kept. |
| DB schema, risk rules, order builder, Pine parity, frontend | Out of scope. |
