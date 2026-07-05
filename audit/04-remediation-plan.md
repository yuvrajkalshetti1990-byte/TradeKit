# Phase 4 — Remediation Plan

**Date:** 2026-07-03 | **Mode:** READ-ONLY | **Branch:** local-300

---

## Remedy Classification Key

| Type | Meaning |
|------|---------|
| **FIX** | One-time code change, done once, closed |
| **AUTOMATION** | Recurring task worth scripting (daily, pre-market, post-session) |
| **SKILL** | Reusable procedure worth encoding for future agent sessions |

A **SKILL** is only recommended if the procedure will be repeated across sessions. One-time fixes do not get skills.

---

## Phase A — Order Safety P0s (do first, in order)

These must be resolved before LIVE execution is enabled. None of them require LIVE to be on.

| # | Finding (from 02) | Remedy Type | Effort | Action |
|---|-------------------|-------------|--------|--------|
| A1 | G6: dual PAPER adapter (broker_adapters.py vs paper_adapter.py) | FIX | S | Confirm which path `ExecutionService` uses for PAPER. Delete orphan. Blocked on owner answer (STOP gate). |
| A2 | G5: two parity_diff.py copies | FIX | S | Pick one; update imports; delete the other. Owner must pick `parity/parity_diff.py` as authoritative (matches ARCHITECTURE.md). |
| A3 | G8: HDFC Sky artifacts not removed | FIX | S | Delete `auth_model.py`; remove HDFCSkyAdapter class; remove HDFC OAuth block from `auth_routes.py`. Requires owner approval — STOP gate. |
| A4 | G7: no signal log table | FIX | M | Add `signal_log` to `db/models.py`; write a row from `strategy_runner.py` on every signal event. Additive, no behavior change. See 03-target-architecture M2. |
| A5 | G3: partial fill handling absent | FIX | M | Add partial-fill reconciliation to `live_order_poller.py`. Log + alert; do NOT auto-retry (operator decision). See 03-target-architecture M3. |
| A6 | G4: no intra-session recon after crash | FIX | M | Add periodic recon call (every 30 min during market hours) inside `live_order_poller.py`. Alert if any ACKNOWLEDGED order has no fill after 5 min. |
| A7 | G1: real Zerodha send not implemented | FIX | L | Implement `ZerodhaSendCapableAdapter.place_order()` with real KiteConnect call. **Requires explicit user approval before any coding starts. STOP gate.** |

---

## Phase B — Reliability & Observability P1s

Do after Phase A. Safe in any order within this phase.

| # | Finding (from 02) | Remedy Type | Effort | Action |
|---|-------------------|-------------|--------|--------|
| B1 | G9: no circuit breaker for sustained feed failure | FIX | S | Count consecutive empty-bar events in `strategy_runner._run_loop()`; halt + alert after 3 consecutive failures. |
| B2 | G14: no SQLite WAL mode + no backup | AUTOMATION | S | `PRAGMA journal_mode=WAL` in `db/database.py init_db()`. Add daily backup cron on production server. |
| B3 | G15: no `/health` endpoint | FIX | S | Add `GET /health` to `main.py` returning engine + broker status. Add to nginx upstream health check. |
| B4 | G12: Stoxxo-only alerting | FIX | M | Extend `alert_engine.py` with a second notification channel (Telegram bot preferred — webhook, no library needed). Critical events: feed degraded, order rejected, kill switch engaged, recon mismatch. |
| B5 | G13: StrikePricesTable engine-down audit | FIX | S | Frontend-only audit: test every error path in `StrikePricesTable.tsx` renders OFFLINE explicitly (no zero-row, no stale fallback). |
| B6 | G2: fill → trade bridge end-to-end proof | FIX | M | Write integration test: submit dry-run order → simulate fill event in poller → verify `trade_state.banked` / `pnlPoints` updated. Proves the bridge before enabling real send. |
| B7 | G16: save_operational_event invalid kwargs | FIX | S | Fix call sites in `strategy_runner.py` to match function signature. Small, isolated fix. |
| B8 | G17: fetchLiveTrades hardcoded to NIFTY | FIX | S | Wire `index` prop through `AccountSummary.tsx` to both fetch calls (lines ~337, ~372). |
| B9 | G18: manual trades scope mismatch | FIX | S | Add `?date=today` filter to `GET /api/v1/manual-trades`; update `OngoingTradesTable.tsx` frontend sum. |

---

## Phase C — Cleanup & Extraction P2s

Low risk, lower priority. Do after Phase A+B are stable.

| # | Finding (from 02) | Remedy Type | Effort | Action |
|---|-------------------|-------------|--------|--------|
| C1 | G10: AI analysis router inert but mounted | FIX | S | Remove `ai_analysis_router` mount from `main.py` until MCP is available. Move `app/ai_analysis/` to `tools/`. |
| C2 | G11: backtest runs in-process on live server | FIX | S | Add market-hours guard on `POST /api/v1/backtest/replay` (reject 09:10–15:40 IST). |
| C3 | Loose root scripts | FIX | S | Move `testbfile.py`, `replace_market_strikes.py`, `rewrite_strike_table.py` (repo root) + `pythonbackend/` root loose scripts to `pythonbackend/tools/`. Update `.gitignore`. |
| C4 | validation_engine + stats_engine in strategy/ | EXTRACT | S | Move to `app/telemetry/`. No behavior change; import path update only. |
| C5 | Daily reconciliation report | AUTOMATION | M | Script: post-session (15:40 IST), compare `live_orders` FILLED vs `trades` rows. Log mismatch. Push summary to Stoxxo/Telegram. |
| C6 | Pre-market health check | AUTOMATION | S | Script: at 08:55 IST, run readiness checks (token valid, symbol master fresh, risk config present). Alert if any fails. |

---

## Skills (reusable procedures to encode)

| Skill | Trigger | Rationale |
|-------|---------|-----------|
| **add-broker-adapter** | Each time a new broker is integrated | Procedure: create adapter in `app/adapters/`, register in `broker_registry.py`, wire `ExecutionService` dispatch, add `ZerodhaResolutionError`-equivalent for symbol resolution, add unit tests for gate chain |
| **release-checklist-live** | Before each LIVE enablement | Procedure: parity cert gates pass, restart parity pass, WAL confirmed, risk config set, kill switch test, signal_log populated in last PAPER session, /health green, readiness endpoint green, operator present at terminal |
| **post-session-recon** | Each trading day end | Procedure: run `scripts/live_reconcile.py`, compare live_orders vs broker tradebook, confirm all ACKNOWLEDGED → FILLED, export daily P&L summary |

---

## Effort Key

- **S** — Small: 1–3 hours, single file or targeted change
- **M** — Medium: 1–2 days, multi-file, requires test coverage
- **L** — Large: 3–5 days, new capability, requires design approval + integration test + operator dry-run

---

## STOP Gates Summary

These require explicit user approval before any code is written:

1. **A1 (G6):** Which PAPER adapter is active — `broker_adapters.py` or `paper_adapter.py`? Delete the orphan after confirmation.
2. **A3 (G8):** HDFC Sky deletion. Confirm all HDFC OAuth flows are unused.
3. **A7 (G1):** Real Zerodha send implementation. Highest risk item in the entire codebase. Requires operator present, PAPER tested, risk limits set, kill switch verified.
4. **S9 + S10 (from 03):** First LIVE end-to-end test. Explicit approval + operator at terminal required.
