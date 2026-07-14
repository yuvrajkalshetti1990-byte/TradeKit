# RCA 2026-07-14 — No ignore-logic entry + phantom Zerodha BUY + reconciliation stuck

**Status:** root causes proven from prod logs + DB. No code changed yet (Class C → approval gate).
**Headline:** the token/tick P0 is genuinely fixed — ticks flowed all day. Today's failure is a
*different, deeper* one: **in LIVE mode a StrategyRunner entry can never be submitted at all**,
because the submit gate demands a CLEAN reconciliation verdict that **nothing in production ever
records**. The Zerodha BUY you closed was a **phantom exit** on a position that was never opened.

---

## Evidence (prod, 2026-07-14)

| Source | Fact |
|---|---|
| `error.log` ×178 | `LIVE_EXEC_BLOCKED \| action=PLACE_ORDER \| reason=SUBMIT_GATE:RECONCILIATION_STATE_BLOCKING` |
| `error.log` ×89 | `ENTRY_REJECTED_BY_ADAPTER \| strike=S3 \| code=LIVE_SEND_BLOCKED \| reason=CE:SUBMIT_GATE:…RECONCILIATION_STATE_BLOCKING; PE:…` |
| `live_orders` (today) | 2 rows: `NIFTY2671424050CE/PE`, **BUY**, qty 65, **FILLED**, `correlation_id = SR_SHORT_EXIT_S3_2026-07-14 14:30:40…`, **`trade_id` EMPTY** |
| `trades` (today) | **zero rows** — no trade was ever created |
| `live_reconciliation_state` | `status=RECONCILIATION_REQUIRED`, reasons `["BROKER_ORDER_DB_MISSING","FILL_MISMATCH","POSITION_LOCAL_ORPHAN"]` |
| `error.log` | `TRUTH_RECOVERY_LOCAL_ORPHAN_UNMAPPED \| symbol=NIFTY2671424050CE / PE — no live_orders trade mapping` |
| `error.log` | 61× `LIFECYCLE RECONCILIATION: Previous session … ended uncleanly → CRASH_RECOVERY`; 59× `LIFECYCLE_SELF_HALT (STALE_DATA)`; 61× `EXEC_ORCH_AUTOSTART_ENGINE` |
| prod `.env` | `LIVE_LIFECYCLE_RUNTIME_ENABLED` is **NOT set** (`LIVE_TRUTH_RECOVERY_ENABLED` is) |

Start time was **not** the problem: `configuredStartTime=09:15:40`, deadline `09:17:40`, symbols
subscribed, token valid, ticks flowing (`TICK_QUEUE_DROP` proves the tick loop ran).

---

## RC-1 (P0) — LIVE entries are structurally impossible: no CLEAN reconciliation is ever recorded

`live_reconciliation.is_live_entry_blocked_by_reconciliation()` is fail-closed:

```
no row (NOT_RUN/MISSING) → BLOCK
stale row (prior session) → BLOCK
RECONCILIATION_REQUIRED   → BLOCK
fresh CLEAN (this IST session) → ALLOW      ← the ONLY unblocking condition
```

Who can write `CLEAN`? Only `mark_reconciliation_clean()`, reachable from:
- `auto_unblock_transient_if_healthy()` — **TRANSIENT blocks only**, and gated on
  `LIVE_LIFECYCLE_RUNTIME_ENABLED=true` (not set in prod).
- `_run_readonly_reconciliation()` — its own docstring: *"DORMANT by default — **nothing calls
  this automatically**; it is invoked by the operator CLI / M2 proof / a future enable-gated
  scheduler."*

And `startup_recovery_scan()` (the one thing wired into `main.py:92`) **returns early with
`reconciled: False` when the DB is clean — it never records CLEAN.**

⇒ The gate is permanently closed. **Every** LIVE strategy entry — forced or signal — is rejected.
This would have blocked today's entry even with a perfect token, perfect ticks and perfect timing.
Only the manual CLI path was ever exercised end-to-end, which is why this was never seen.

Current state is worse: the recorded reasons (`POSITION_LOCAL_ORPHAN`, `FILL_MISMATCH`) classify
as **PERMANENT**, so even enabling the flag will not auto-clear it — and there is **no route/UI
action to resolve it** (matches `PRODUCTION_READINESS_AUDIT.md` P1-5).

## RC-2 (P0, financial) — phantom exit sent real BUY orders to Zerodha

`live_execution_service.py:110` / `:121`:

```python
if intent != "EXIT":      # ENTRY only: submit gate + risk gate
    ...is_new_live_submit_blocked(...)
```

Exits deliberately bypass the submit gate and the risk gate so an open position can **always** be
flattened (LIVE-13 P0). That is correct — **but nothing verifies the position actually exists.**

Sequence today:
1. 09:15:40 entry attempt → both legs rejected (`LIVE_SEND_BLOCKED`) → **no live position**.
2. The runner's in-memory state nonetheless held a SHORT on S3 (`trade_id` empty ⇒ no trade row;
   most plausible source: `lSig=-1` persisted into `strike_state` while the entry submit was
   in-flight, then rehydrated by one of the **61 CRASH_RECOVERY restarts**).
3. 14:30:40 IST — **time exit** (`short.time_exit_hour=14, minute=30`) fired on that phantom short.
4. Exit path skipped every gate → real **BUY CE + BUY PE** hit Zerodha → FILLED → you were left
   long a straddle and closed it manually.

The same footprint exists on **2026-07-13** (BUY CE+PE pair with no preceding SELL) — this has
happened at least twice.

## RC-3 (P1) — restart/self-halt loop manufactures CRASH_RECOVERY

`LIFECYCLE_SELF_HALT (STALE_DATA)` fires post-close (data legitimately stops at 15:30), the
orchestrator auto-restarts the engine (`EXEC_ORCH_AUTOSTART_ENGINE`), which halts again — 59/61
cycles. Every unclean end ⇒ next start classifies `CRASH_RECOVERY` ⇒ `LIVE_RECONCILIATION_REQUIRED`.
This both pollutes the reconciliation state and is the restart engine behind RC-2's rehydration.

## RC-4 (P1) — the decision line is invisible in production

`MARKET_OPEN_ENTRY_DECISION`, `WS_STARTED`, `TICK_FIRST_QUOTE_RECEIVED`, `TICK_LOOP` are all
`logger.info`. Production captures **WARNING+ only** (pm2 `error.log`); `out.log` holds nothing but
uvicorn access lines. The single line LIVE-25 built to answer *"why didn't it enter"* is discarded,
and **no log line carries a timestamp**. We debugged today's incident blind, from the DB.

---

## Implementation plan

### Fix 1 (P0) — a real, session-scoped reconciliation that can record CLEAN
- Set `LIVE_LIFECYCLE_RUNTIME_ENABLED=true` in prod `.env`.
- `startup_recovery_scan()`: when the DB scan is clean **AND** a read-only broker check confirms no
  open orders/positions for the account, call `mark_reconciliation_clean(source="STARTUP")` for the
  current IST session. Never mark clean on a DB-only "looks empty" — require positive broker
  verification (stay fail-closed).
- Run the same pass pre-open (hook into the existing 09:01 auto-start / 09:08 auto-strike step) so a
  CLEAN verdict exists in the current session *before* 09:15:40.
- Files: `app/services/live_lifecycle_runtime.py`, `main.py` (lifespan step), `app/services/auto_schedule.py`.

### Fix 2 (P0) — exits must prove the position exists
- In `live_execution_service`, for `intent == "EXIT"`: require a linked LIVE entry — a non-empty
  `trade_id` **or** a matching filled entry order / open broker position for that instrument in the
  current session. Otherwise **refuse** and log `EXIT_REJECTED_NO_LIVE_POSITION` (WARNING).
  Keep the gate-bypass for *genuine* positions — never re-block a real flatten.
- In the runner's exit path: never route an exit LIVE when the trade being exited has no LIVE entry
  fill (phantom / PAPER-origin state exits in PAPER only).
- Persist the rollback: after `ENTRY_REJECTED_BY_ADAPTER`, immediately `save_strike_state` so a
  restart cannot rehydrate `lSig=-1`; and do not persist `strike_state` while an entry submit is
  in-flight.
- Files: `app/services/live_execution_service.py`, `app/strategy/entry_coordinator.py`,
  `app/strategy/exit_coordinator.py`.

### Fix 3 (P1) — stop the halt/restart loop
- Do not raise `STALE_DATA` self-halt outside market hours; do not auto-restart the engine post-close.
- Mark the session cleanly on an intentional stop so the next boot is `CLEAN_START`, not `CRASH_RECOVERY`.
- Files: the lifecycle/self-halt owner + `app/services/execution_orchestrator.py`.

### Fix 4 (P1) — make production observable
- Logging config with `LOG_LEVEL=INFO` + a formatter carrying **timestamps** (IST) and level; ensure
  INFO reaches a persisted file. At minimum promote `MARKET_OPEN_ENTRY_DECISION` to WARNING.
- Files: `main.py` logging setup (+ pm2 config).

### Fix 5 (P1) — operator "resolve reconciliation" action
- Route + Validation-tab button: run the read-only broker verification; if the account is flat and
  consistent, record CLEAN for the session with an audit event. This is the missing manual-intervention
  exit hatch (today the state is stuck with no way out).
- Files: `app/routes/live_readiness_routes.py` (or a new `live_reconciliation_routes.py`), Validation tab UI.

### Immediate (tonight, no code) — clear the stuck state
The broker is already flat (you closed the position). The orphan rows + `RECONCILIATION_REQUIRED`
must be resolved before any LIVE session, otherwise entries stay blocked regardless of the fixes.

---

## Recommendation for tomorrow

**Do not run LIVE tomorrow until Fix 2 ships.** Until exits verify position existence, another
phantom exit can put real, unwanted positions in your account — that is exactly what happened today
and on 07-13, and it costs real money in a way a blocked entry does not.

- **Option A (recommended):** set Selected Mode = **PAPER** tomorrow. Ignore logic fires, the entry
  is recorded, we prove the 09:15:40 path end-to-end with zero broker risk — then ship Fixes 1–5 and
  go LIVE with evidence.
- **Option B:** ship Fix 1 + Fix 2 + clear the reconciliation state tonight, with tests, and go LIVE
  tomorrow. Feasible but it is same-day surgery on the execution boundary (frozen-file territory).
