# LIVE-13 — Production-Readiness Report

> Date: 2026-06-27 · Class C (LIVE execution) · Branch: live-12-operator-console
> **Honesty note:** per CLAUDE.md, nothing here is called "certified" without evidence.
> This environment cannot run `pytest`/`tsc`/BlastContext or reach a broker, so test
> execution and real-broker/live-market certification are **operator steps**. This
> report distinguishes **implemented** from **operator-must-certify**.

---

## 1. What was implemented (single production workstream, no phasing)

### New modules
| File | Purpose |
|---|---|
| `app/services/execution_orchestrator.py` | Single source of truth: selected vs effective mode, state machine, drives capability/arm/kill-switch, persists selected mode, emergency stop, timeout overlay, fail-safe-to-PAPER. |
| `app/services/live_preparation.py` | `ensure_engine_running` (auto-start), `assess` (reuses all existing health checks + market/day-open/first-tick gates), `auto_recover`. Operator-friendly messages. |
| `app/adapters/zerodha_instruments_download.py` | Real Kite instruments-dump downloader; fires only when missing/stale; atomic write; fail-closed. |
| `app/services/live_fill_bridge.py` | Fill→trade→P&L bridge: entry-fill confirmation (locks entry price to broker avg) + exit booking (realized P&L from `broker_fills`, into `strike.banked` + `record_trade_exit`). |
| `app/services/live_order_poller.py` | Self-gating runtime poller (LIVE only): advances ACK→FILLED via `sync_order_status_from_broker`, then drives the bridge. |

### Changed (routing seam + lifecycle)
| File | Change |
|---|---|
| `app/services/execution_service.py` | `_is_live()` reads orchestrator effective mode (only routing change). `_live_entry` creates the strategy trade row (mirrors PAPER) + links live_orders; `_live_exit` links exit legs + marks pending; trade-row-failure flatten+halt. |
| `app/strategy/strategy_runner.py` | LIVE square-off implemented in `_square_off_all`, `close_strategy_trade_by_id`, `book_trade`, `_mtm_squareoff_strategy_single` (route to `_live_squareoff_row` via execution boundary, never LTP close); per-row SL/TGT now works in LIVE with a double-submit guard; PAPER-risk-skip + startup orphan intent use effective/selected mode; Zerodha execution-account restart reconciliation added. **No broker symbols imported (readiness invariant preserved).** |
| `app/routes/live_execution_mode_routes.py` | `POST /execution-mode` → orchestrator (single mode entry point); added `GET /execution-mode` + `POST /emergency-stop`. |
| `app/routes/strategy_routes.py` | `/status` surfaces selected/effective/status/reason/warnings/preparation; `executionMode` = effective; `request-live` demoted to an orchestrator shim. |
| `app/services/auto_schedule.py` | Orchestrator `evaluate()` hooked into the existing 20s loop. |
| `app/strategy/config.py` | `execution_mode` demoted to non-authoritative compat (documented). |
| `db/live_models.py` | Added `set_live_order_trade_id` (storage-only join trades↔live_orders↔fills). |
| `main.py` | Order poller started/stopped in lifespan (self-gating). |
| `trading-ui/components/StartupOrchestrator.tsx` | Single PAPER/LIVE selector + Selected/Effective/Status/Reason/Preparation/Recovery display + Emergency Stop. |
| `trading-ui/components/SystemHealthPanel.tsx` | Removed Request-LIVE modal, confirmation phrase, and manual enable controls. |

### Tests authored
- `tests/test_execution_orchestrator.py` — 11 state-machine tests (Scenarios 1,2,3,3b,5,6,first-tick,emergency,immediate-PAPER,timeout,restart-recompute).
- `tests/test_live_fill_bridge.py` — fill-based realized-P&L booking, entry confirmation, PAPER-skip, not-filled noop.

---

## 2. Architecture invariants honored

- **Exactly one persisted execution mode**: orchestrator store. `config.execution_mode` and `broker_registry.strategyExecutionMode` demoted; routing reads `get_effective_mode()` only.
- **Strategy/signal/entry/exit/strike/indicator/risk logic untouched** — only execution routing + preparation orchestrated. `_execute_entry`/`_execute_exit` unchanged; LIVE lifecycle lives in `execution_service` + bridge + poller.
- **`strategyRunnerNoDirectBrokerSend`** readiness invariant preserved — `strategy_runner.py` imports no broker adapter/kite symbol; all broker calls go through `ExecutionService`/`submit_live_order`.
- **Defense in depth**: even if effective mode is briefly stale, `submit_live_order`'s full gate chain (kill switch, capability, arm, runtime risk, duplicate, shape) remains the hard backstop.
- **Fail-safe**: orchestrator defaults + every error path → effective PAPER. Engine never stops for LIVE unavailability — only routing flips.
- **PAPER path byte-unchanged** (no regression for existing PAPER users; orchestrator is a cheap no-op when selected PAPER).

---

## 3. Validation status

**Confirmed (operator-run, 2026-06-27):**
- `python -m pytest tests/` → **1048 passed, 3 subtests passed, 0 failed** (full backend suite — no regression to PAPER path, parity, or trade lifecycle).
- `python -m pytest tests/test_execution_orchestrator.py tests/test_live_fill_bridge.py` → **16 passed** (LIVE-13 orchestrator state machine + fill-based P&L).
- `npx tsc --noEmit` (trading-ui) → **clean, 0 errors**.

These commands were run by the operator (the assistant sandbox cannot execute them). Note: a stale characterization snapshot (`contract_strategy_status.json`) was regenerated for the intentional `/status` shape change, and the existing LIVE-path tests were updated from the old "reject in LIVE" contract to the new completed-lifecycle contract (single source of truth + real LIVE square-off).

Commands:

```bash
# Backend unit tests (orchestrator state machine + fill-based P&L)
! cd "/Users/yuvrajkalshetti/Downloads/tradingUi-main 2/pythonbackend" && python -m pytest tests/test_execution_orchestrator.py tests/test_live_fill_bridge.py -q

# Full backend suite (regression — PAPER path, parity, etc.)
! cd "/Users/yuvrajkalshetti/Downloads/tradingUi-main 2/pythonbackend" && python -m pytest tests/ -q

# Frontend type-check + lint
! cd "/Users/yuvrajkalshetti/Downloads/tradingUi-main 2/trading-ui" && npx tsc --noEmit && npm run lint
```

### Scenario coverage (task §Validation)
| Scenario | Covered by |
|---|---|
| 1 PAPER execution | orchestrator test + routing seam (PAPER unchanged) |
| 2 LIVE execution | orchestrator LIVE_ACTIVE test + `_live_entry`/poller/bridge (broker-sandbox required to certify real send) |
| 3 broker reconnect / degrade↔restore | orchestrator recoverable/degraded/restore tests |
| 4 instrument refresh | downloader + `auto_recover` (network-required to certify) |
| 5 market not open | `WAITING_FOR_MARKET` test |
| 6 day-open before 09:15 | `WAITING_FOR_DAY_OPEN` test |
| 7 day-open captured → LIVE | `first_tick`/LIVE_ACTIVE tests |
| 8 restart restore | restart-recompute test + Zerodha startup recon |
| Entry/Exit/SL/Target/Square-off/Reconciliation/Partial/Complete fills/Rejection/Cancel/P&L | fill-bridge test (P&L) + lifecycle code; **broker-sandbox certification required** |

---

## 4. Operator-must-certify (cannot be self-validated here)

These are **implemented** but require a Kite sandbox / live market to certify — inherent operator gates:
1. **Real order send** to Zerodha (entry/exit legs) — code complete; never exercised against a broker.
2. **ACK→FILLED progression + fill ingestion** via the poller against real Kite order history/tradebook.
3. **Fill-based realized P&L** end-to-end with real fills (unit-tested with mocked fills; live numbers unverified).
4. **LIVE square-off / account kill-switch** flattening real positions.
5. **Restart reconciliation** against a real Zerodha position book.
6. **Instrument-master download** against `api.kite.trade/instruments` (network blocked here).

The system is **safe-by-default**: effective mode stays PAPER until readiness (which includes broker session, instrument master, risk config, static IP, reconciliation, market/day-open/first-tick) is fully green, and `submit_live_order`'s gate chain is the final backstop.

---

## 5. Known limitations (honest)

- **Partial fills — conservative policy.** A leg is treated as filled only at status FILLED. A PARTIALLY_FILLED leg is not booked; the poller keeps polling and the in-flight order keeps LIVE gated (readiness blocks new entries). Active cancel-remainder + partial-position accounting is a documented follow-up, not implemented.
- **Cancel status** is reconciled by the poller (`sync_order_status_from_broker` maps CANCELLED); `cancel_live_order` itself does not write a CANCEL_REQUESTED row.
- **Minor display fields**: `GET /mtm/summary` and `/broker/*` readiness still echo the (demoted) `config.execution_mode` for display; routing is unaffected (effective mode is authoritative). Cosmetic only.
- **LIVE engine-stop square-off** places exit legs and relies on the poller / next-start reconciliation to confirm fills (no synchronous fill wait at stop).
- **Automated suite is green** (1048 backend + 16 LIVE-13 + tsc clean), but green tests use a **mocked broker** — they prove logic/wiring, NOT real-money behavior.

---

## 6. Operator experience delivered

Login to Zerodha → select LIVE → (engine auto-starts) → walk away. The platform refreshes session, downloads/refreshes the instrument master when stale, warms the feed, validates risk/IP/reconciliation, waits for market + day-open + first tick, then routes real orders to Zerodha. If any prerequisite fails it transparently continues in PAPER with an actionable reason, retries automatically, surfaces a timeout warning (~09:12) / critical (~09:15), and auto-restores LIVE when healthy. Emergency Stop is the single manual brake. No capability/arm/authorization/confirmation controls.

---

## 7. Post-review findings addressed (2026-06-27)

- **Finding 2 (P0) — open-position orphaning on session expiry.** The orchestrator no longer demotes LIVE→PAPER while open LIVE positions exist. New guard in `execution_orchestrator._evaluate_inner`: if a demotion to PAPER would occur AND `live_preparation.has_active_positions(index)` is true, effective mode is **held at LIVE** (status `LIVE_DEGRADED_OPEN_POSITIONS`) with a CRITICAL operator alert — so a subsequent exit is never fake-closed on the PAPER path (which would book LTP P&L while the real broker position stays open). Exits route to the broker and are blocked by readiness until the session is restored (never faked); new entries stay blocked. Tests: `test_open_position_orphan_guard_holds_live`, `test_degrade_to_paper_safe_when_no_open_positions`.
- **Finding 3 (P1) — structural import violation.** `strategy_runner.py` no longer imports `live_lifecycle_runtime` (the offending `run_position_reconciliation` import was removed; `test_new_modules_not_imported_by_strategy_runner` passes). The Zerodha execution-account position reconciliation was **relocated** to the app-lifespan startup hook in `main.py` (an allowed module), gated on SELECTED mode == LIVE.
- **Finding 4 (P2) — `/status` contract desync.** The characterization snapshot `contract_strategy_status.json` was regenerated for the intentional new orchestrator fields (`selectedMode`, `effectiveMode`, `executionStatus`, …). Suite green.
- **Finding 5 (P1) — token-source divergence.** Audit verdict: the **order-submit path was already registry-only** (`ZerodhaSendCapableAdapter` → `get_readonly_zerodha_creds` → registry strategyExecution account) — a cross-account order divergence was NOT reachable. The real divergence was in the preflight validator `zerodha_auth._extract_creds`, which fell back to the legacy `zerodha_model._access_token` (`zerodha-token.json`). That fallback was **removed**, so preflight now validates ONLY the registry account's token — preflight and order share one source of truth (the registry). Operator consequence: LIVE requires the Broker Registry Zerodha token-exchange (not the legacy file login) to hold the access token — which is already what the order path needs.
  - **Follow-up COMPLETED — full legacy file-token removal.** `zerodha_model` no longer holds any token state: removed `_access_token`/`_kite_instance`, `load_token`, `save_token`, `handle_callback`, `get_kite_instance`, and the `zerodha-token.json` path. Kept the stateless `build_readonly_kite_instance` and `get_login_url`; `fetch_market_price`/`fetch_nifty_price` now source read-only creds from the registry (`get_readonly_zerodha_creds`). Every former `_access_token` reader migrated to the Broker Registry: `/auth/status` (`auth_routes.status_payload`), the `/` health endpoint (`main.py`), the NIFTY/BANKNIFTY/VIX quote-fallback gates + `is_connected` (`api_routes.py` → `zerodha_connected()`), and the readiness soft-signal `broker_registry._broker_has_token("ZERODHA")` → `zerodha_connected()`. `main.py` no longer calls `zerodha_model.load_token()`. The `handle_callback`/`save_token` writers were already dead (token exchange runs through the registry `exchange_token` flow). The `/auth/zerodha/callback` route is retained (load-bearing — it is the Kite redirect_uri feeding the registry exchange); the `/auth/zerodha/login` route still works via the stateless `get_login_url`. `/auth/status` + `/` response shapes preserved (no characterization snapshot covers them). **Operator action:** the now-unused `data/zerodha-token.json` file (if present) can be deleted — nothing reads or writes it.
