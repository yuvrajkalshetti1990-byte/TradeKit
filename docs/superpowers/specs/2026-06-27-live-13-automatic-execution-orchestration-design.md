# LIVE-13 — Automatic LIVE/PAPER Execution Orchestration

> Status: DESIGN (approved-with-changes, pending spec review)
> Date: 2026-06-27
> Owner: Yuvi
> Class: C (LIVE execution, broker, trade lifecycle, market-data ownership)
> This document is intended to become the **frozen architecture** for automatic execution orchestration.

---

## 1. Objective

Replace the manual LIVE-activation flow (operator authorization, server arm, capability buttons, the "Request LIVE" confirmation modal, the `request-live` / `execution-mode` orchestration routes) with a **fully automatic** execution workflow.

The **PAPER/LIVE selector is the only execution control** exposed to the operator. (Plus one retained **Emergency Stop** brake — see §10.) Everything required for LIVE execution is prepared, recovered, and routed automatically.

Operator workflow becomes:

1. Login to Zerodha.
2. Select PAPER or LIVE.
3. Start Engine (or it auto-starts when LIVE is selected).
4. Walk away.

---

## 2. Decisions locked (from brainstorming)

1. **Auto real-send, keep kill switch.** When LIVE is selected and health is green, the orchestrator auto-manages capability + arm and real orders flow to Zerodha. The kill switch is **retained** as a one-button emergency abort (outside the enable flow).
2. **Build a real instrument-master downloader** (Kite instruments dump → CSV) — `master_freshness()` only detects staleness today; there is no fetcher.
3. **Automate + retain enforcement.** Capability / arm / kill-switch / readiness services and their routes (`PUT /live/capability`, `PUT /live/execution-arm`) are **kept**. The orchestrator becomes their **only driver** during normal operation; they are removed from the operator flow but not deleted.
4. **No new mode API** — extend the existing `POST /api/v1/live/execution-mode` to be the single source of truth for selected mode; consolidate the divergent `POST /strategy/request-live` into it.
5. **Complete the full LIVE order lifecycle in this single workstream.** No temporary degradation phase, no deferral, no feature flag. The lifecycle (entry, ACK→FILLED, partial/complete fills, exit, SL, target, time exit, manual exit, square-off, restart recovery, reconciliation, P&L, rejection, cancel) is implemented and validated end-to-end. Effective-LIVE requires the lifecycle to be functioning as a permanent runtime prerequisite — not a flag to flip later.
6. **No silent preparation.** Time-anchored timeout/warning states (warning ~09:12, critical ~09:15, configurable) surface when auto-prep has not completed in time.
7. **Exactly one persisted execution mode (single source of truth).** The orchestrator's store is the only persisted execution-mode authority. `config.execution_mode` and `broker_registry.strategyExecutionMode` cease to be independent authorities; every component reads the orchestrator accessor. Routing decisions come only from the orchestrator.

---

## 3. Core concept — Selected vs Effective mode

| | Owner | Persisted | Meaning |
|---|---|---|---|
| **Selected mode** | Orchestrator, in its own store `data/execution_orchestrator.json` (global, authoritative) | Yes | Operator's desire: `PAPER` or `LIVE` |
| **Effective mode** | Orchestrator (computed; never trusted from disk) | No | `LIVE` iff `selected==LIVE` **and** all health green; else `PAPER` |

**Single source of truth.** Selected mode is one global operator choice and lives ONLY in the orchestrator's JSON store (`data/execution_orchestrator.json`). `config.execution_mode` and `broker_registry.strategyExecutionMode` are **no longer independent authorities** — every component reads the orchestrator accessors (`get_selected_mode()` for display, `get_effective_mode()` for routing/behavior). The `config.execution_mode` field is retained only as a derived/compat value and is never used for a routing decision.

**Effective-mode default.** `effective_mode()` defaults to `PAPER` (fail-safe) until the first `evaluate()` has confirmed all-green health; it can only ever return `LIVE` after a successful evaluation.

**The single routing change:** `ExecutionService._is_live()` (`app/services/execution_service.py:31-36`) changes from reading `config.execution_mode` to reading `orchestrator.effective_mode()`.

Strategy logic, signal generation, entry conditions, exit *conditions* (when/why to exit), strike calculation, the risk engine, and reconciliation *logic* are **untouched**. Only execution routing and automatic preparation are orchestrated.

> Note on other `config.execution_mode` readers: every site that currently branches behavior on `config.execution_mode` (e.g. PAPER-only row-risk skip in `strategy_runner.py`, square-off guards) will be reviewed and pointed at **effective mode** so behavior matches what is actually executing. These are mechanics changes, not strategy-logic changes.

---

## 4. New component — `ExecutionOrchestrator`

File: `app/services/execution_orchestrator.py`. Singleton. Owns:

- `selected_mode`, `effective_mode`, `status`, `reason`, `warnings[]`, `prep_started_at`.
- `set_selected_mode(mode)` — persists selected mode; if LIVE, auto-starts the engine (if not running) and begins preparation. Routes through the existing `auto_schedule`/`start_runner` machinery — does not duplicate startup.
- `evaluate()` — the periodic tick: run preparation → recovery → recompute effective mode → update status/reason/warnings → auto-drive capability/arm/kill-switch.
- `get_state()` — feeds the status API.

**Driver loop:** `evaluate()` is called every ~20s, piggybacked on the existing `auto_schedule` tick loop (`_TICK_SECONDS=20`) to avoid a second scheduler. Continuous → continuous auto-recovery and auto-promotion.

**Defense in depth:** `effective_mode()` returns the last computed value (cheap, ≤20s old) at order time, and `submit_live_order()`'s full gate chain (kill switch, capability, arm, runtime risk, duplicate, shape, idempotency) remains the **final hard backstop**. Even a momentarily stale effective mode cannot push a real order through a closed gate.

### 4.1 Status machine

```
PAPER                       selected=PAPER (terminal-stable)
PREPARING_LIVE              selected=LIVE, prep in progress, before deadline
WAITING_FOR_MARKET          prep green, market not open yet (not a failure)
WAITING_FOR_DAY_OPEN        market open, day-open not captured yet (not a failure)
WAITING_FOR_FIRST_TICK      day-open captured, fresh LTP/first tick pending
LIVE_ACTIVE                 effective == LIVE
DEGRADED_PAPER              selected=LIVE but a prerequisite failed → routing PAPER + reason
PREP_TIMEOUT_WARNING        selected=LIVE, not LIVE_ACTIVE by warning deadline (~09:12)
PREP_TIMEOUT_CRITICAL       selected=LIVE, not LIVE_ACTIVE by critical deadline (~09:15)
```

Timeout deadlines (`prepWarnTimeIst` default `09:12`, `prepCriticalTimeIst` default `09:15`) are config-driven. `PREP_TIMEOUT_*` are overlay warnings on top of the underlying status (e.g. still `DEGRADED_PAPER`), carried in `warnings[]`, so the operator always sees *why* prep has not completed.

---

## 5. Automatic preparation (`app/services/live_preparation.py`)

Reuses existing machinery; each step returns `(ok, recoverable, operator_message)`. The orchestrator auto-retries recoverable steps every tick; non-recoverable steps surface an actionable message and stay PAPER.

| Step | Reuses | Recoverable? | Operator message on failure |
|---|---|---|---|
| Broker session / profile | `broker_registry.get_strategy_execution_session_status()`, `zerodha_auth.validate_zerodha_profile()` | No (needs OAuth) | "Broker login required." / "Broker session expired. Automatic retry in progress." |
| Instrument master | `zerodha_resolver.master_freshness()` + **NEW** downloader (§7) | Yes | "Refreshing instrument master…" → "Instrument master refreshed successfully." |
| Market-data warm | `strategy_runner._start_ws()` + `_tick_feed_watchdog` | Yes | "Reconnecting market feed…" |
| Risk config | `live_risk_config.get_risk_config()` | No | "Risk configuration missing." |
| Reconciliation | `live_lifecycle_runtime.scan_in_flight_live_orders()` + LIVE restart recon (§6.4) | Yes | "Reconciling open positions…" |
| Adapter / exec health | `is_live_execution_available()` | Partial | "Execution service unavailable. Retrying." |
| Static IP | `m2_preflight.egress_ip_proof()` | No | "Static IP is not allowlisted." |
| Capability / arm / kill-switch | `set_capability`, `set_arm_state`, kill-switch disengage | n/a (orchestrator-driven) | — |
| LIVE lifecycle health | runtime poller alive, reconciliation clean (§6) | Yes | "Reconciling open positions…" |

When LIVE selected and all green: orchestrator sets capability=True, arm=True, disengages kill switch (unless operator emergency-stop is engaged), and `evaluate_live_readiness()` passes → effective=LIVE.

Aggregation: reuse `live_readiness.evaluate_live_readiness()` (already covers auth/session, instrument master, risk config, recon, capability/arm/kill-switch, static IP, market-data freshness, day-open). The orchestrator translates its internal `blockers[]` into operator-friendly messages (§11) — **no internal gate names are ever shown**.

---

## 6. LIVE order lifecycle completion (the bulk of the work)

Audit verdict: the LIVE path is wired but **fill-blind** — an ACK is treated as a position open/close while no strategy `trades` row, `realized_pnl`, or `strike.banked` is written, and nothing advances ACK→FILLED. The following are completed and validated in this workstream (no deferral, no flag).

I will complete the **execution mechanics**; I will not change *when/why* the strategy enters or exits.

### 6.1 Fill-confirmed lifecycle + fill-based P&L (BLOCKER)
- On a LIVE entry ACK: create a strategy `trades` row linked to both legs via `live_orders.trade_id` (currently never populated) + shared `straddle_group_id`. Mark the position **PENDING_FILL**, not open.
- A runtime poller (§6.2) advances orders to FILLED; only when **both legs are FILLED** is the strategy position marked open, using broker `average_price` (from `broker_fills`) as the entry price — never `strike.close`.
- On a LIVE exit ACK: mark **PENDING_EXIT_FILL**; on confirmed fills, close the strategy trade and book `realized_pnl` and `strike.banked` from `broker_fills.fill_price`.
- The runner's strike-state mutations (`lSig`, `ep`, `current_trade_id`, flat reset) move from "on ACK" to "on confirmed fill" for the LIVE path. PAPER path is unchanged.

### 6.2 Runtime order-status poller (BLOCKER)
- Wire a live-session poller that calls `live_order_sync.sync_order_status_from_broker()` for in-flight `live_orders` on an interval, writing `broker_fills` and advancing statuses. Bridge confirmed fills → strategy trade open/close + P&L (§6.1).
- Started/stopped with the engine in LIVE; idempotent; read-only against the broker except the order it is reconciling.

### 6.3 LIVE square-off (BLOCKER)
- Replace the hard-reject guards in `_square_off_all`, the per-row SL/TGT path (`_squareoff_row_by_id`), Book, and MTM/account square-off with a real broker square-off that reuses `_live_two_leg(intent="EXIT")`, then reconciles confirmed fills and books realized P&L.
- ACCOUNT-scope kill-switch square-off in LIVE must actually flatten real positions (today it logs-and-returns).

### 6.4 LIVE restart reconciliation against the Zerodha execution account (BLOCKER)
- Add a LIVE-mode restart reconcile keyed on `effective`/`execution_mode` (not `trading_mode`/FYERS) that reconciles open Zerodha positions + in-flight `live_orders`/`broker_fills` against runtime strategy state, rebuilds `strike.banked`/`current_trade_id` from fill truth, and **blocks new LIVE entries until clean** (wire `is_new_live_submit_blocked` / `run_position_reconciliation` into LIVE startup). Until clean, effective stays PAPER with reason "Reconciling open positions…".

### 6.5 Partial-fill policy (HIGH)
- Define intra-leg partial-fill handling: a bounded wait for completion, then cancel-remainder, with partial-position accounting reflected in the strategy trade and P&L. `_live_two_leg` extends beyond the current ACKNOWLEDGED-only success check.

### 6.6 Cancel persistence (MEDIUM)
- `cancel_live_order` persists a `CANCEL_REQUESTED` transition + event to `live_orders` (symmetric with `submit_live_order`) and prechecks the order exists.

### 6.7 Naked-leg recovery (MEDIUM)
- `_partial_fail_closed` (one leg ACK, other failed) relies on the now-wired poller/recon (§6.2/6.4) to actually flatten a confirmed naked leg, not only emit a CRITICAL log.

---

## 7. Instrument-master downloader

File: `app/adapters/zerodha_instruments_download.py`. Fetches the Kite instruments dump and writes `data/zerodha/instruments.csv` atomically (temp file → rename). Triggered by the orchestrator only when `master_freshness()` reports stale. Fail-closed: download failure → stay PAPER, reason "Refreshing instrument master…", retry next tick.

---

## 8. API changes

- **Extend (single source of truth):** `POST /api/v1/live/execution-mode` `{mode: PAPER|LIVE, reason?, updatedBy?}` → `orchestrator.set_selected_mode(mode)`. It stops doing its own capability+arm+registry juggling.
- **Consolidate:** `POST /strategy/request-live` is removed; its only legitimate effect (transition to LIVE) is served by `execution-mode`.
- **Keep (orchestrator-driven, not operator-facing):** `PUT /live/capability`, `PUT /live/execution-arm`, `GET /live/readiness`, `GET /live/risk-config`.
- **Retain emergency brake:** `POST /api/v1/live/emergency-stop` (engages kill switch + forces effective PAPER). Reuses the kill-switch service.
- **Extend status:** `GET /api/v1/strategy/status` gains `selectedMode`, `effectiveMode`, `executionStatus`, `executionReason`, `executionWarnings[]`, and a `preparation[]` checklist (each step + operator-friendly message, **no internal gate names**).

---

## 9. Frontend

- **Remove** the "Request LIVE" modal + capability/arm/readiness operator controls in `SystemHealthPanel.tsx` (the confirmation phrase "I UNDERSTAND REAL ORDERS WILL BE PLACED" goes away).
- **Add** the single PAPER/LIVE selector in `StartupOrchestrator.tsx` (selecting LIVE auto-starts the engine), displaying **Selected Mode / Effective Mode / Status / Reason (when degraded)** + the actionable preparation checklist and notifications.
- **Retain** a small, visually-separate **Emergency Stop** affordance.
- View-only; reads `/strategy/status`. No frontend computation of execution state.

---

## 10. Graceful degradation, recovery, emergency stop

- The engine **never stops** because LIVE is unavailable — only routing flips. Scheduling, strike generation, indicators, signals, reconciliation continue.
- Degrade → `DEGRADED_PAPER` + reason. Continuous retry of recoverable steps. When healthy again → auto-promote, reason "Automatically restored LIVE execution."
- **Emergency Stop** (retained brake): engages the kill switch and forces effective PAPER with reason "Emergency stop engaged." While operator-engaged, the orchestrator will **not** auto-disengage; the operator clears it explicitly. This is the only non-selector execution control, and it is an abort, not an enable.

---

## 11. Operator message mapping (no internal names)

| Internal condition | Operator message |
|---|---|
| Zerodha session invalid/missing | "Broker login required." |
| Zerodha session expired | "Broker session expired. Automatic retry in progress." |
| Instrument master stale, refreshing | "Refreshing instrument master…" |
| Instrument master refreshed | "Instrument master refreshed successfully." |
| Before market open | "Waiting for market open." |
| Day-open not captured | "Waiting for Day Open." |
| First tick / fresh LTP pending | "Waiting for first market tick." |
| Risk config missing | "Risk configuration missing." |
| Egress IP not allowlisted | "Static IP is not allowlisted." |
| Lifecycle not certified | "LIVE order lifecycle not yet certified." |
| Any degrade | "Switched to PAPER because LIVE execution is currently unavailable." |
| Recovery | "Automatically restored LIVE execution." |
| Prep past warning deadline | "LIVE preparation has not completed by 09:12 — <pending step>." |
| Prep past critical deadline | "LIVE preparation has not completed by 09:15 — <pending step>." |

---

## 12. Restart safety (Scenario 8)

Orchestrator persists only `selectedMode`. On restart it recomputes effective from live health (never trusts a persisted "effective LIVE"), resumes the prep loop, and runs LIVE restart reconciliation (§6.4) before any LIVE entry.

---

## 13. Testing & validation

- **Unit:** orchestrator state machine (selected/effective transitions, degradation, promotion, timeout warnings, restart restore); message mapping; routing seam (effective PAPER → PaperAdapter; effective LIVE → `submit_live_order` path with the adapter send mocked).
- **Lifecycle:** fill-confirmed open/close + fill-based P&L; poller advancing ACK→FILLED; LIVE square-off; restart reconciliation; partial-fill; cancel persistence — all with the Kite HTTP layer mocked (no real broker).
- **Scenario tests** for Validation Scenarios 1–8 (§15).
- **Sandbox constraint:** Bash file access to the project is blocked in this environment, so `pytest` / `tsc` / `npm` cannot be run by the assistant. Tests will be authored and then executed by the operator via the `! <command>` prompt (or after a sandbox adjustment). Real-money validation (live Zerodha session, live market) cannot occur in this environment and is an operator step.

---

## 14. Scope, risks, frozen boundaries

**In scope:** execution routing seam, orchestrator + preparation + recovery, instrument-master downloader, LIVE order lifecycle completion (§6), status/API/UI, removal of manual LIVE controls (UI + consolidated routes).

**Out of scope / unchanged:** strategy logic, signal generation, entry/exit *conditions*, strike calculation, indicator math, risk-engine *formulas*, Pine parity. Frozen files (`entry_engine.py`, `db/models.py` schema semantics, `indicator_model.py`, `incremental_engine.py`, `regime_engine.py`) are not modified except where the lifecycle requires additive persistence; any such touch is called out in the plan with justification.

**Risks:**
- §6 is essentially building out the dormant LIVE execution engine — the largest and highest-risk part. It touches the P&L ownership chain (fill-based P&L) and trade lifecycle. It will be additive and gated behind `LIVE_LIFECYCLE_CERTIFIED`.
- Real auto-send removes human pre-trade confirmation; the kill switch is the only retained brake.
- `strategy_runner.py` is high-risk; lifecycle changes there are confined to LIVE-path mechanics and run through BlastContext before edits.

**Build order (single workstream — engineering dependency order, NOT shipped phases):**
1. Single-source-of-truth execution-mode accessor + `ExecutionOrchestrator` skeleton + routing seam (`ExecutionService` reads the orchestrator).
2. LIVE order lifecycle completion (§6) — fill-confirmed P&L, runtime poller, LIVE square-off, restart reconciliation, partial fills, cancel persistence, rejection handling.
3. Automatic preparation + recovery + instrument-master downloader + timeout/warning states.
4. Status API + frontend selector/display + emergency stop + removal of manual controls.
5. End-to-end tests + scenario validation + production-readiness report.

All of the above ship together as one production-ready system; no intermediate temporary architecture is released.

---

## 15. Validation scenarios (must demonstrate)

1. PAPER selected → orders execute only in PAPER.
2. LIVE selected, all healthy → orders execute in Zerodha.
3. LIVE selected, broker session expires → auto-retry; success → LIVE; failure → PAPER with reason shown.
4. Instrument master stale → auto-refresh (downloader) → LIVE restored.
5. Market not open → "Waiting for market open." (no error).
6. Day-open unavailable before 09:15 → "Waiting for Day Open." (no error).
7. Market opens, day-open captured → LIVE becomes active automatically.
8. Restart → selected mode, preparation state, and effective routing restore correctly (incl. LIVE restart reconciliation).

Plus: prep timeout warning ~09:12 and critical ~09:15 surface a clear operator message (change #6).
