# SESSION HANDOFF — day_open determinism + LIVE-7A two-leg execution

> Branch: `local-300` · **NOTHING COMMITTED** (user verifies locally first) · Date: 2026-06-24
> All work below is **uncommitted working-tree changes**. LIVE is **hard-disabled** and must stay that way.

---

## 1. What this session did (two workstreams)

### A. day_open determinism fix (COMPLETE + validated, NOT committed)
Made `day_open` deterministic across environments. Previously `LIVE_TICK_0915_CONFIRMED` (each env's
independently-received first tick) became authoritative within a ±10pt tolerance → Local vs Staging
diverged (proven: S3 5.3pt, S4 8.0pt). day_open feeds `_calc_regime_str`/`_calc_trade_type` →
`can_enter_short/long`, so it is **trading-critical**, not cosmetic.

**New authority order (in `strategy_runner.py`):**
1. `BROKER_OPTION_OPEN_0915` — Fyers exchange `open_price` (CE+PE), confirmed at ~09:15:00, deterministic. PRIMARY.
2. `FINALIZED_CANDLE_0915` — validator/corrector (>1.0 divergence corrects).
3. `REST_CANDLE_0915` — fallback.
4. `LIVE_TICK_0915_PROVISIONAL` — display-only, `confirmed=False`, **never authoritative** (was `_CONFIRMED`).
- Removed `_broker_prov` tick-overwrite path and the ±10pt `_LIVE_TICK_CORRECTION_TOL` keep-branch.
- `openReliable` auto-follows (`= day_open_confirmed`).

**Live-proof recorder:** `pythonbackend/scratch/monitor_dayopen_dual.py` — read-only, 1 Hz, captures per-strike
day_open from Local (localhost) + Staging (SSH→loopback, bypasses nginx Basic-auth). 2-day log retention.
A cron job was installed to run it 09:13 IST (one-shot 2026-06-24). PASS = empty `dayopen_diff_*.jsonl`.
**Live cross-env determinism proof is still PENDING** (needs a real 09:15 window; unit/characterization proof is done).
Staging = server `72.60.202.180` (`/root/TradeKit`, pm2), commit `7061792` (main, contains the fix). SSH key auth works.

### B. LIVE-7A — two-leg LIVE execution architecture (COMPLETE + certified WITH GAPS, NOT committed)
Wired StrategyRunner → ExecutionService → (dormant) Zerodha LIVE path, and made it a correct two-leg straddle.
LIVE never sends (capability False, kill switch engaged, readiness NO-GO). Steps done:
- **T3 ownership:** all 4 close paths (`_square_off_all`, `book_trade`, `_mtm_squareoff_strategy_single`,
  `close_strategy_trade_by_id`) rerouted from direct `paper_execution_adapter.close_strategy_trade(...)` →
  `self.execution_service.execute_exit(...)`. PAPER byte-identical (kwargs forwarded verbatim). 0 direct closes remain.
- **T2B builder:** `execution_service._build_live_legs` builds **two legs** (CE+PE), resolver-based Zerodha
  `tradingsymbol` (single authority: `resolve_zerodha_instrument` + `resolver._INDEX_EXCHANGE` + `Segment.OPTIDX.value`,
  same path manual orders use), `qty = lots × lot_size`, side from direction. Fail-closed if resolver fails.
- **T2C:** proved the submit gate self-blocked leg-2 (NOT SUPPORTED at the time).
- **T2D:** made `is_new_live_submit_blocked` **straddle-group-aware** — sibling leg sharing `straddle_group_id`
  is one action, not concurrent. Added persisted `straddle_group_id` column to `live_orders` (additive/idempotent).
  UNKNOWN/recon/duplicate/kill/rate still block. **Defect found & fixed (§F):** `_live_two_leg` keyed success on
  `sent` (transmitted) but a REJECTED leg is `sent=True` — fixed so a leg is accepted only if `sent AND status=="ACKNOWLEDGED"`,
  preventing a silent naked-leg position.
- **T3/T4/T7/T8 certifications:** architecture certified (no bypass, guard chain intact, fail-closed reconciliation,
  restart-safe, ACK≠FILLED, dup-fill-safe). Verdict: **ARCHITECTURE_CERTIFIED_WITH_GAPS** / **FINAL_NOT_READY** for a real order.

---

## 2. Files changed (all UNCOMMITTED, branch `local-300`)
**Production (modified):**
- `pythonbackend/app/strategy/strategy_runner.py` — day_open authority (sites 1-5) + T3 close-path reroute.
- `pythonbackend/app/services/execution_service.py` — two-leg builder, group_id, fail-closed, partial-fill, §F fix.
- `pythonbackend/app/services/live_execution_service.py` — pass `straddle_group_id` to gate + persist.
- `pythonbackend/app/services/live_lifecycle_runtime.py` — group-aware submit gate + scan returns group.
- `pythonbackend/db/live_models.py` — `straddle_group_id` column (DDL + additive + insert).

**Tests (modified):** `tests/test_day_open_acquisition.py`, `tests/test_strategy_runner_live_wiring.py`.
**New:** `tests/test_live7a_t2b_order_builder.py`, `tests/test_live7a_t2c_two_leg_gate.py`,
`tests/test_live7a_t2d_group_gate.py`, `tests/fixtures/zerodha_instruments_min.csv`, `scratch/monitor_dayopen_dual.py`.

---

## 3. Validation status (all GREEN as of session end)
```bash
cd pythonbackend
python3 -m pytest tests/characterization/ -q                 # 54 passed (PAPER byte-identical)
python3 -m pytest tests/test_live7a_t2b_order_builder.py tests/test_live7a_t2c_two_leg_gate.py \
                  tests/test_live7a_t2d_group_gate.py tests/test_strategy_runner_live_wiring.py -q  # 39 passed
python3 -m parity.test_restart_parity                         # RESTART PARITY PASSED
# broad live suite (squareoff/send-adapter/manual-submit/m2-proof/runtime-lifecycle/request-live/dry-run/live-models): 134 passed
```
Note: `python` is not on PATH — use `python3`. Pre-commit hook needs `--no-verify` (known false positive on `indicator_model`).

---

## 4. Remaining LIVE blockers (NONE are code defects — all missing prerequisites)
1. **P0** Zerodha instruments master MISSING (`data/zerodha/instruments.csv`) → resolver fail-closes, no order constructible.
2. **P0** Broker auth/session/static-IP not established (`zerodhaConnected:false`).
3. **P0** Risk limits unconfigured (dailyMtm/dailyLoss/maxLots/maxOpenOrders all null).
4. **P0** M2 proof MISSING (`proof_status()={'state':'MISSING'}`); + **no position-book reconciliation** (position is fills-derived only — gap G1).
5. **P1** No operational runbook / formal human recovery path; LIVE square-off is intentionally rejected (manual via broker terminal).
6. **P1 (advisory)** Replay/backfill entries route through `_live_entry` with no explicit "non-submitting" assertion (currently fully gated; fix before capability flip).

These do NOT block LIVE today only because capability=False + kill switch + readiness NO-GO. Next architectural step
the user named: **LIVE-7A "replay-suppression" gap** (advisory) — not yet approved.

---

## 5. HARD CONSTRAINTS (carry into next session)
- **Never commit/push without being asked.** User verifies locally first.
- LIVE stays disabled: do NOT flip `LIVE_SEND_CAPABILITY_IMPLEMENTED` (False), do NOT disengage kill switch,
  do NOT modify readiness/auth/risk/env, do NOT place broker orders.
- PAPER behavior must stay byte-identical (gate on the 54 characterization tests).
- Class C work (strategy/MTM/DB/broker/execution/LIVE) needs Planner → approval gate before code (per CLAUDE.md).
- `strategy_runner.py`, `entry_engine.py`, `indicator_model.py`, `incremental_engine.py`, `regime_engine.py`,
  `trade_state.py` are high-risk — explain blast radius before editing. DB persistence in `db/models.py`/`db/database.py` is FROZEN
  (`db/live_models.py` is LIVE-specific and was safely edited additively).

---

## 6. Loose ends
- **forgeos exec-scan** (`forgeos exec-scan --path pythonbackend --project .`) COMPLETED OK (exit 0):
  275 files, 2044 functions, 3442 call edges, 1450 state symbols. `forgeos_status` works (graph store valid).
  (An earlier "missing exec_edges.yaml" error was just the mid-write window — resolved.)
  Note: `forgeos doctor` shows credentials FAIL (`$ANTHROPIC_API_KEY` not set) — only needed for forgeos `mentor`/`audit`.
- Memory file `project_dayopen_determinism_fix.md` exists; consider adding a `project_live7a_two_leg_state.md`.

---

## 7. Suggested next actions (pick one)
- Commit this work to `local-300` and open a PR (only when the user says so).
- Address the advisory replay-suppression gap (Class C → needs a plan + approval first).
- Run the live day_open determinism proof at the next 09:15 IST window via the recorder.
- Begin the P0 prerequisites (instruments master / auth / risk limits / M2 proof) — operational, not code.
