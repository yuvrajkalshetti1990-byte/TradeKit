# Phase 3 — Target Architecture

**Date:** 2026-07-03 | **Mode:** READ-ONLY | **Branch:** local-300

> This is a proposal only. No changes are made here. Explicit user approval required before any migration step begins.

---

## Core Purpose (restated)

> **Generate straddle-selling signals per Pine parity logic → pass risk checks → place orders on Zerodha (primary) or Fyers (market data only today).**

Everything in the codebase either serves this pipeline or is a candidate for removal.

---

## 1. Minimal Target Architecture

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                              Market Data Layer                              │
│  Fyers WS (tick)        Fyers REST (candles)        Zerodha REST (quotes)  │
│      └──────────────────────────┬───────────────────────┘                  │
│                                 ▼                                           │
│                    data_engine.py  ←  symbol_generator.py                  │
│                    (CE+PE → synthetic straddle)                             │
└──────────────────────────────────┬──────────────────────────────────────────┘
                                   │
┌──────────────────────────────────▼──────────────────────────────────────────┐
│                           Signal Engine (frozen)                            │
│  incremental_engine → indicators → regime_engine → directional_state       │
│                    → signal_engine → entry_engine / exit_engine             │
│                    → strike_state (S1..S5 per-strike state)                 │
│                              ↓ signal_log (NEW)                             │
└──────────────────────────────────┬──────────────────────────────────────────┘
                                   │ OrderIntent (side, lots, correlation_id)
┌──────────────────────────────────▼──────────────────────────────────────────┐
│                              Risk Gate                                      │
│  ① kill_switch  ② capability/arm  ③ rate_limit                             │
│  ④ in_flight_gate  ④b runtime_risk  ⑤ duplicate  ⑥ shape  ⑦ correlation   │
└──────────────────────────────────┬──────────────────────────────────────────┘
                                   │ passes all gates
┌──────────────────────────────────▼──────────────────────────────────────────┐
│                            Order Router                                     │
│   PAPER → PaperExecutionAdapter (default, fully functional)                 │
│   LIVE  → ZerodhaSendCapableAdapter (real KiteConnect, gated)               │
│                       ↓ live_orders DB (ACK → FILLED)                      │
└──────────────────────────────────┬──────────────────────────────────────────┘
                                   │ fills
┌──────────────────────────────────▼──────────────────────────────────────────┐
│                        Fill → P&L Bridge                                    │
│   live_order_poller: order status → fill → trade_state.banked / pnlPoints  │
│   trade_state.py + db/models.py: trade lifecycle + realized P&L             │
└──────────────────────────────────┬──────────────────────────────────────────┘
                                   │
┌──────────────────────────────────▼──────────────────────────────────────────┐
│                          Observability Layer                                │
│  signal_log table  │  live_order_events table  │  Stoxxo webhook           │
│  /api/v1/strategy/table-snapshot               │  /health endpoint         │
│  /api/v1/mtm/summary                           │  daily SQLite backup      │
└─────────────────────────────────────────────────────────────────────────────┘

                        │ JSON snapshot │
                        ▼              ▼
              trading-ui/ (view-only Next.js)
              StrikePricesTable, AccountSummary, OngoingTradesTable
```

**One responsibility per layer.** Signal engine never touches broker SDK. Risk gate is stateless and injectable. Order router dispatches to exactly one adapter per mode. Fill bridge is the sole writer of realized P&L from broker fills.

---

## 2. What Gets Deleted/Extracted from Phase 1

### DELETE (dead code, confirmed safe after owner approval)

| Item | Why |
|------|-----|
| `app/models/auth_model.py` | HDFC Sky auth, removed per main.py comment |
| One copy of `parity_diff.py` | Duplicate; Architecture R4 |
| `testbfile.py` (repo root) | Loose scratch |
| `replace_market_strikes.py` (repo root) | Old migration script |
| `rewrite_strike_table.py` (repo root) | Old migration script |
| HDFCSky class in `app/strategy/broker_adapters.py` | Dead broker adapter |
| HDFC OAuth block in `auth_routes.py` | Dead auth path |

### EXTRACT (move out of core; keep available as tools)

| Item | Move To | Why |
|------|---------|-----|
| `app/ai_analysis/` + `ai_analysis_routes.py` | `tools/ai_analysis/` | Inert when MCP unavailable; not core |
| `app/strategy/validation_engine.py` | `app/telemetry/validation_engine.py` | Not in signal path |
| `app/strategy/stats_engine.py` | `app/telemetry/stats_engine.py` | Not in signal path |
| `pythonbackend/` root loose scripts (`audit_*.py`, `test_*.py`, etc.) | `pythonbackend/tools/` | Ops tooling, not runtime |
| `trading-ui/app/ai-analysis/` | Optional/feature-flag | Inert UI page |
| `trading-ui/app/backtest/` | Optional/feature-flag | Dev tooling |

### KEEP (core, no move)

Everything listed in `01-inventory.md §2 Core-Path Inventory`.

---

## 3. Missing Pieces to Complete the Pipeline

These must be built before LIVE is enabled. In priority order:

### M1 — Real Zerodha Send (GATED)

`ZerodhaSendCapableAdapter.place_order()` must call `kite.place_order()`. Currently dry-run only.

**Boundary:** All 8 gates in `live_execution_service.py` must pass. The adapter change is local; the gate chain is already correct.

**Risk:** Highest risk item. One off-by-one in lot size or wrong `transaction_type` places a real order in the wrong direction.

**Rollback:** `live_send_allowed()` → `False` disables send without code deploy. Kill switch is the hard stop.

### M2 — Signal Log Table

Add `signal_log` table to `db/models.py`:
```
signal_log(id, timestamp, index, strike_label, signal_type, regime, reason,
           traded BOOL, trade_id FK nullable)
```
Write a row in `strategy_runner.py` every time `signal_engine.py` returns a signal, whether or not it leads to a trade.

### M3 — Partial Fill Reconciliation

On each `live_order_poller` tick: compare `filled_qty` vs `requested_qty`. If `filled_qty < requested_qty` after fill-complete event, generate an alert and mark the order `PARTIAL_FILL`. Do not auto-retry (position size change needs operator decision).

### M4 — Circuit Breaker for Feed Failure

In `strategy_runner._run_loop()`: count consecutive empty-bar events. After 3 consecutive failed candle fetches, set `invariant_breach=True`, halt, call `alert_engine.send_alert("FEED_DEGRADED")`.

### M5 — `/health` Endpoint

```python
@app.get("/health")
async def health():
    return {"ok": True, "engineRunning": runner.state.engine_running, "brokerConnected": ...}
```

### M6 — SQLite WAL Mode + Daily Backup

In `db/database.py` `init_db()`: `PRAGMA journal_mode=WAL;`. On production server: add cron to copy `strategy_data.db` to `backups/strategy_data_YYYYMMDD.db` at 15:45 IST daily.

---

## 4. Migration Plan (ordered steps, each independently testable, each reversible)

| Step | Action | Test | Reversible? |
|------|--------|------|-------------|
| S1 | Resolve parity_diff.py duplicate (delete one, update imports) | Run parity cert gates | Yes — git revert |
| S2 | Delete HDFC Sky artifacts (auth_model.py, HDFCSky adapter class, HDFC auth routes) | Unit tests pass; `/auth/fyers` still works | Yes |
| S3 | Move loose root scripts to `pythonbackend/tools/` | No import paths break | Yes |
| S4 | Add `signal_log` table (M2) + write to it in strategy_runner | Query signal_log after a PAPER session | Yes (table additive) |
| S5 | Add `/health` endpoint (M5) | `curl /health` returns 200 | Yes |
| S6 | Enable SQLite WAL mode (M6) | Existing tests pass | Yes |
| S7 | Add circuit breaker for feed failure (M4) | Inject mock empty-bar; confirm halt | Yes (configurable threshold) |
| S8 | Add partial fill reconciliation (M3) | Mock partial fill event in poller | Yes |
| S9 | Implement real Zerodha send in `ZerodhaSendCapableAdapter` (M1) | DRY RUN first (gate 2 still off); then paper-test with 1 lot at market hours | Yes (disable via kill switch) |
| S10 | First LIVE end-to-end test (1 lot, manual trigger, immediate cancel) | Confirm live_orders DB row + broker confirms | Partial (cancel immediately) |

**Steps S1–S8 do not touch the live order path.** They are safe to sequence without LIVE approval. **S9 requires explicit user approval before implementation.** S10 requires explicit approval and direct operator presence.

---

*Next: audit/04-remediation-plan.md*
