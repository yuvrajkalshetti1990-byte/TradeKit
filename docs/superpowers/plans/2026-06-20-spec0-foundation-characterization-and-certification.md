# SPEC-0 + SPEC-0A + SPEC-0B Foundation (Characterization, Certification, Ownership Map) — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Build the behavioral characterization harness (SPEC-0), the certification infrastructure (SPEC-0A), and the StrategyRunner ownership map (SPEC-0B) — the complete no-production-code foundation required before any frozen-file refactor (SPEC-1).

**Architecture:** Pure additive test + snapshot + baseline + doc scaffolding. Boots the existing `StrategyRunner` against the 4 `data/golden_scenarios/*.json` in a temp SQLite DB; captures golden outputs (values, decisions, indicators, state, day-open, reconciliation, rehydration, stale-day-open); layers measurement infra (coverage matrix, API contracts, state snapshots, query baseline, perf + real-runtime + memory baselines, stop conditions); and produces the ownership map. **No production file is modified.**

**Tech Stack:** Python 3.12, pytest, aiosqlite, `parity/` tooling, FastAPI TestClient, httpx for the real-runtime baseline.

## Global Constraints

- **LOCAL-ONLY — DO NOT COMMIT.** No `git commit`/`git push`. Checkpoints stage locally only. (Overrides writing-plans default.)
- **NO production code change.** Only `pythonbackend/tests/characterization/`, `docs/superpowers/baselines/2026-06-20/`, and `docs/superpowers/` may be created. If a task seems to need a production edit, STOP and escalate.
- **Frozen files READ-ONLY:** `strategy_runner.py`, `entry_engine.py`, `indicator_model.py`, `incremental_engine.py`, `regime_engine.py`, `trade_state.py`.
- **Determinism:** reproducible inputs, canonical/sorted JSON, floats rounded; no wall-clock/random in captured output.
- **Snapshots encode CURRENT truth** — every test PASSES on the unmodified tree.
- **Run from `pythonbackend/`** unless stated.
- Reference patterns: runner build + direct method-call in `tests/test_mtm_scope_isolation.py` and `tests/test_last_session_date_bootstrap.py`; JSON round-trip + field-compare in `parity/test_restart_parity.py`.

---

## File Structure

- `tests/characterization/{__init__.py, conftest.py, _harness.py, golden/}` — harness + golden outputs.
- `tests/characterization/test_*.py` — SPEC-0 characterization tests.
- `tests/characterization/{contracts/, state_snapshots/}` — SPEC-0A snapshot fixtures.
- `docs/superpowers/baselines/2026-06-20/{replay_coverage_matrix.md, perf_baseline.md, perf_baseline.json, realruntime_baseline.md, mem_baseline.md, stop_conditions.md}` — SPEC-0A artifacts.
- `docs/superpowers/2026-06-20-strategy-runner-ownership-map.md` — SPEC-0B.

---

## SPEC-0 — Characterization Harness

### Task 1: Golden-scenario loader + temp-DB runner boot fixture

**Files:** Create `tests/characterization/{__init__.py, _harness.py, conftest.py}`, `tests/characterization/test_harness_smoke.py`.

**Interfaces — Produces:** `load_scenario(name)->dict`; fixture `runner_for_scenario(name)->StrategyRunner` (temp-DB bound, with `.strikes`, `.state`, `.lot_size`, `.replay_to_end()`, `.build_table_snapshot()`, `.closed_trades_for(label)`, plus per-bar capture hooks); `canonical_json(obj)->str`; `assert_or_capture(name, obj)`.

- [ ] **Step 1: Write failing test** (`test_harness_smoke.py`):

```python
from tests.characterization._harness import load_scenario, canonical_json

def test_loads_all_four_golden_scenarios():
    for n in ["gap_up_day", "high_vol_day", "sideways_day", "trending_day"]:
        sc = load_scenario(n)
        assert set(sc) >= {"name", "index", "date", "strikes"}
        assert sc["strikes"]["S3"]

def test_canonical_json_key_order_independent():
    assert canonical_json({"b": 1.0000001, "a": 2}) == canonical_json({"a": 2, "b": 1.0000001})
```

- [ ] **Step 2: Run → FAIL** — `python -m pytest tests/characterization/test_harness_smoke.py -v` → `ModuleNotFoundError`.
- [ ] **Step 3: Implement** `_harness.py` (loader, `_round_floats`, `canonical_json`, `assert_or_capture` — see the code in the prior plan revision / restart_parity pattern) and `conftest.py` `runner_for_scenario`.
  > DISCOVERY POINT (only one in this plan): write `runner_for_scenario` by reading `tests/test_mtm_scope_isolation.py` (runner build) and `tests/test_last_session_date_bootstrap.py` (DB-bound runner + `_process_bar`/`_backfill_strikes` surface) and replicating their exact construction, bound to `tmp_path`. The per-bar capture hooks (used by Tasks 9/10) wrap the same read path — no production edit.
- [ ] **Step 4: Run → PASS** — both smoke tests green.
- [ ] **Step 5: Checkpoint (LOCAL — do not commit)** — `git add` the new files; `git status --short`; DO NOT commit.

### Task 2: P&L / banked characterization (4 seeding sites)
**Files:** `tests/characterization/test_pnl_banked.py` + `golden/pnl_banked_<scenario>.json`.
- [ ] **Step 1:** Failing parametrized test over 4 scenarios capturing `{per_strike_banked, per_strike_pnl_points, account_realized, daily_realized}` via `assert_or_capture`.
- [ ] **Step 2:** Run → FAIL (driver not wired).
- [ ] **Step 3:** Implement `replay_to_end()` feeding `scenario["strikes"]["S3"]` candles through the read path.
- [ ] **Step 4:** Run → PASS (captures golden).
- [ ] **Step 5:** Run twice → PASS both (determinism).
- [ ] **Step 6:** Checkpoint (LOCAL — do not commit).

### Task 3: Snapshot-row characterization (:4799/4982/5101)
**Files:** `test_snapshot_rows.py` + golden.
- [ ] Failing test → run FAIL → implement `build_table_snapshot()` accessor → PASS (capture) → checkpoint (local).

### Task 4: strike_state serialization characterization
**Files:** `test_strike_state.py` + golden.
- [ ] Capture `{lbl: strike.to_state_dict()}` end-of-session → FAIL → implement accessor → PASS (capture) → checkpoint (local).

### Task 5: Day-open acquisition + reliability characterization
**Files:** `test_day_open.py` + golden. Reference `tests/test_day_open_acquisition.py`, `tests/test_day_open_reliability.py`.
- [ ] Drive 09:15 provisional + 09:18 confirm; capture `{day_open, day_open_source, day_open_confirmed, open_reliable, day_open_mismatch}` per strike → FAIL → implement → PASS (capture) → checkpoint (local).

### Task 6: Candle reconciliation characterization
**Files:** `test_reconciliation.py` + golden. Reference `app/replay/candle_reconciliation.py`, `tests/test_live_reconciliation.py`.
- [ ] Capture reconciliation result (accepted/rejected/off-grid counts + final bar count) → FAIL → implement read-only call → PASS (capture) → checkpoint (local).

### Task 7: Rehydration — CLEAN_START vs CRASH_RECOVERY
**Files:** `test_rehydration.py` + golden.
- [ ] Replay→persist→fresh runner; capture seeded banked/realized under both modes into `{clean_start, crash_recovery}` → FAIL → implement `rehydrate(db_path, mode)` (read-only `_sync_strike_state_from_db`) → PASS (capture) → checkpoint (local).

### Task 8: Invariant assertions
**Files:** `test_invariants.py`.
- [ ] `banked == Σ realized/(1*lot)` per strike → FAIL → implement `closed_trades_for` → PASS → checkpoint (local).

### Task 9: Signal / entry / exit DECISION characterization (Condition 9)
**Files:** `tests/characterization/test_decisions.py` + `golden/decisions_<scenario>.json`.
**Interfaces — Consumes:** Task 1 per-bar capture hooks.
- [ ] **Step 1: Write failing test** — per scenario, replay and capture an ordered per-bar decision log:

```python
import pytest
from tests.characterization._harness import assert_or_capture
SCENARIOS = ["gap_up_day", "high_vol_day", "sideways_day", "trending_day"]

@pytest.mark.parametrize("scenario", SCENARIOS)
def test_decision_characterization(runner_for_scenario, scenario):
    runner = runner_for_scenario(scenario)
    log = runner.replay_capturing_decisions()  # ordered list of per-bar decision dicts
    # each entry: {bar, lSig, lSigLong, entry: {fired,label,reason}|None,
    #              exit: {fired,label,reason}|None, forced_entry_used}
    assert_or_capture(f"decisions_{scenario}.json", log)
```

- [ ] **Step 2: Run → FAIL** (`replay_capturing_decisions` missing).
- [ ] **Step 3: Implement** `replay_capturing_decisions()` in the harness: a read-only wrapper that records the runner's existing decision outputs each bar (signal flags, entry/exit results + reasons, forced-entry flag) — observing, never altering. Reason strings come straight from the runner (`short_entry_ignore_logic`, `TICK_EXIT_*`, etc.).
- [ ] **Step 4: Run → PASS** (captures golden). This pins *what the engine decided*, catching drift that equal P&L would hide.
- [ ] **Step 5:** Run twice → PASS both.
- [ ] **Step 6: Checkpoint (LOCAL — do not commit).**

### Task 10: Indicator output characterization (Condition 10)
**Files:** `tests/characterization/test_indicators.py` + `golden/indicators_<scenario>.json`.
- [ ] **Step 1: Write failing test** — per scenario, capture per-bar indicator vector:

```python
import pytest
from tests.characterization._harness import assert_or_capture
SCENARIOS = ["gap_up_day", "high_vol_day", "sideways_day", "trending_day"]
FIELDS = ["rsi","roc","ema","vwma","vwap","adx","plus_di","minus_di","chop",
          "supertrend","supertrend_direction","regime","t_mode","t_type","lead"]

@pytest.mark.parametrize("scenario", SCENARIOS)
def test_indicator_characterization(runner_for_scenario, scenario):
    runner = runner_for_scenario(scenario)
    series = runner.replay_capturing_indicators(FIELDS)  # list[ {bar, **fields} ]
    assert_or_capture(f"indicators_{scenario}.json", series)
```

- [ ] **Step 2: Run → FAIL.**
- [ ] **Step 3: Implement** `replay_capturing_indicators(fields)` reading the runner's per-bar `IndicatorSnapshot` + regime classification (read-only). Floats canonicalized to 6dp (matches `_round_floats`).
- [ ] **Step 4: Run → PASS** (captures golden). Complements `parity_diff`/`tv_parity_diff` with a scenario-bound golden.
- [ ] **Step 5:** Run twice → PASS both.
- [ ] **Step 6: Checkpoint (LOCAL — do not commit).**

### Task 11: Stale-day-open regression (Condition 15)
**Files:** `tests/characterization/test_stale_day_open.py` + golden.
**Context:** Pins the known broker-snapshot corruption / day-open-freshness guard (`vol_traded_today > 0`; `LIVE_TICK_0915_PROVISIONAL` → confirm). A refactor must not silently reintroduce stale day-open.
- [ ] **Step 1: Write failing test** — inject a subscription-snapshot tick with `vol_traded_today == 0` carrying a prior-session LTP at 09:15, then a real tick with `vol>0`; assert the engine (a) does NOT seed day-open/entry from the stale tick, and (b) seeds correctly from the first real tick. Capture the resulting `{day_open, day_open_source, day_open_confirmed}` and that no entry fired off stale data.
- [ ] **Step 2: Run → FAIL** (tick-injection helper missing).
- [ ] **Step 3: Implement** a harness `inject_tick(strike, ltp, vol_traded_today, ts)` calling the same read path `_tick_update` consumes (read-only; no production edit). Use existing tests touching `_tick_update`/day-open as the construction reference.
- [ ] **Step 4: Run → PASS** (captures golden; encodes the current correct rejection behavior).
- [ ] **Step 5: Checkpoint (LOCAL — do not commit).**

---

## SPEC-0A — Certification Infrastructure (gate before SPEC-1)

### Task 12: Replay coverage matrix
**Files:** `docs/superpowers/baselines/2026-06-20/replay_coverage_matrix.md`.
- [ ] Build matrix rows=4 scenarios × cols={live-tick, bootstrap/backfill, CLEAN_START, CRASH_RECOVERY, same-session exit, startup 09:15–09:35}; cell = covering Task(2–11) or `GAP`.
- [ ] Close each `GAP` (new fixture → loop back to the relevant SPEC-0 task) or record explicit written acceptance.
- [ ] Verify `python -m pytest tests/characterization -q` all green. Checkpoint (local).

### Task 13: API contract snapshots (78 endpoints)
**Files:** `tests/characterization/test_api_contracts.py` + `contracts/*.json`.
- [ ] **Step 1: Write failing test** — `TestClient(app)` GET hot endpoints, recurse field-shape (`key→type, nullable`), `assert_or_capture`:

```python
from fastapi.testclient import TestClient
from main import app
from tests.characterization._harness import assert_or_capture
def _shape(o):
    if isinstance(o, dict): return {k: _shape(v) for k,v in sorted(o.items())}
    if isinstance(o, list): return [_shape(o[0])] if o else []
    return type(o).__name__
HOT = ["/api/v1/strategy/table-snapshot","/api/v1/strategy/status","/api/v1/manual-trades","/api/v1/mtm/summary"]
def test_hot_endpoint_contracts():
    c = TestClient(app)
    for ep in HOT:
        assert_or_capture(f"contracts/{ep.strip('/').replace('/','_')}.json", _shape(c.get(ep).json()))
```

- [ ] **Step 2: Run → FAIL** (import) → fix `app` import → **Step 3** capture → **Step 4** PASS (Final-Gate criterion-9 yardstick) → **Step 5** extend list to all 78 endpoints → checkpoint (local).

### Task 14: Runtime state snapshots
**Files:** `test_runtime_state_snapshots.py` + `state_snapshots/`.
- [ ] Capture serialized state at 3 checkpoints (post-warmup, post-first-exit, post-restart) per scenario → FAIL → implement hooks → PASS (capture) → checkpoint (local).

### Task 15: Query baseline (SQL capture)
**Files:** `test_query_baseline.py` + `golden/query_baseline.json`.
- [ ] Trace temp-conn `execute`/`executemany` (statement text + read/write), replay one scenario, capture `{stmt: {count, kind}}` + total write count → FAIL → implement test-only tracer → PASS (Final-Gate criterion-8 yardstick) → checkpoint (local).

### Task 16: Performance baseline — explicit metrics (Conditions 1, 14)
**Files:** `docs/superpowers/baselines/2026-06-20/perf_baseline.md` + `perf_baseline.json`.
- [ ] **Step 1:** Script measuring, per hot endpoint, **absolute** p50/p95/p99 latency (ms) + req/sec under ~15-poller load (1 and 3 tabs); per-call DB open/close ms + count over 60s; candle/tick loop cycle ms. httpx/asyncio only — no external scanners.
- [ ] **Step 2:** Run; write a committed **table of absolute numbers** + method + machine + git-SHA into `perf_baseline.md`; raw JSON alongside. (Not just "≤5%" — the numbers are the reference.)
- [ ] **Step 3:** 3 runs, report variance (sets the perf stop-condition margin). Checkpoint (local).

### Task 17: Real-runtime baseline (Condition 12)
**Files:** `docs/superpowers/baselines/2026-06-20/realruntime_baseline.md`.
- [ ] **Step 1:** Start a genuine backend process (`cd pythonbackend && bash start.sh` or `python main.py`) serving the hot endpoints.
- [ ] **Step 2:** Run the Task-16 measurement script against the **live** process under real poller load; record the same absolute metrics.
- [ ] **Step 3:** Document delta vs the replay baseline (Task 16) — replay can hide event-loop/IO effects; this grounds the numbers. Stop the process afterward. Checkpoint (local).

### Task 18: Memory baseline
**Files:** `docs/superpowers/baselines/2026-06-20/mem_baseline.md`.
- [ ] Measure RSS + peak (psutil / `/usr/bin/time -l`) over steady polling + full-session replay; record absolute MB + method + git-SHA (Final-Gate criterion-7 yardstick). Checkpoint (local).

### Task 19: Stop conditions + per-stage checklist (incl. cert-twice)
**Files:** `docs/superpowers/baselines/2026-06-20/stop_conditions.md`.
- [ ] **Step 1:** Write halt-and-rollback rules from spec §3A.7 with concrete thresholds now that baselines exist: any golden/decision/indicator/state/parity change; contract diff non-empty; query net-new write or count > set threshold; perf regression >5% OR absolute p95 over recorded number by set margin; mem regression >10%; any unexplained delta.
- [ ] **Step 2:** Add the **"certification executed twice, identical results" (Condition 13)** rule and a copy-paste pre-merge checklist for SPEC-1/SPEC-2 Definition-of-Done.
- [ ] **Step 3:** Verify every Final-Gate item (spec §11, incl. criterion 10 cert-twice) maps to a stop condition + a yardstick from Tasks 12–18. Checkpoint (local).

---

## SPEC-0B — StrategyRunner Ownership Map (before SPEC-1) [Conditions 3, 11]

### Task 20: Ownership map
**Files:** `docs/superpowers/2026-06-20-strategy-runner-ownership-map.md`.
- [ ] **Step 1:** Enumerate all 72 `StrategyRunner` methods (`grep -nE '^\s*(async def|def) ' app/strategy/strategy_runner.py`).
- [ ] **Step 2:** For each: classify (a) candle vs tick authority; (b) state mutated (`lSig`,`lSigLong`,`banked`,`pnlPoints`,`tick_high/low`,`active_trades`,`forced_entry_used`,…); (c) read-only vs mutating; (d) callers/callees; (e) which SPEC-0 characterization test covers it.
- [ ] **Step 3:** Flag any method with **no** characterization coverage as a gap → loop back to SPEC-0 to add a test before SPEC-1.
- [ ] **Step 4:** Map proposed SPEC-2 module boundaries (`loops/candle_loop`, `loops/tick_loop`, `pnl/`, `snapshot/`, `rehydration`) onto the method list, confirming each target module is internally cohesive. Checkpoint (local).

---

## Completion Criteria (foundation done — SPEC-1 may then be planned)

- [ ] All `tests/characterization/` green on the **unmodified** tree (`python -m pytest tests/characterization -q`), incl. decisions, indicators, stale-day-open.
- [ ] Golden + decision + indicator + state + contract + query artifacts captured.
- [ ] Replay coverage matrix: no unaccepted gaps; ownership map shows no uncovered method.
- [ ] Perf (explicit absolute metrics) + **real-runtime** + memory baselines recorded with git-SHA + method.
- [ ] Stop conditions documented with concrete thresholds, the cert-twice rule, and a reusable per-stage checklist.
- [ ] Ownership map complete + reviewed.
- [ ] Nothing committed; all artifacts local. SPEC-1 planned only after this is reviewed + approved.

## Out of Scope (explicit)

No production-file edits, no frozen-file edits, no SPEC-1 consolidation, no DB-pool work, no frontend work. Those are separate plans authored after this foundation is approved.

---

## Addendum A — Harness Design Revision (post-Task-1 discovery, 2026-06-20)

Task 1 proved three assumptions in the original harness design were wrong. This addendum supersedes the conflicting parts of Tasks 1/3/9/10. **Execution mode is now NO-COMMIT / working-tree diffs** (environment blocks all git commits: pre-commit hook false-positives; ECC hook forbids `--no-verify`). Recovery is via the ledger + staged file list, not commit SHAs.

1. **Offline replay must mock the data source.** `StrategyRunner._process_bar()` is async and pulls candles via `fyers_model.fetch_strike_candles` (Fyers REST). The harness `replay_to_end()` drives a scenario by monkeypatching `fyers_model.fetch_strike_candles` (and any sibling fetch) to return the golden scenario's candles, OR by calling `bootstrap_from_series()` + `update_indicators_incremental()` directly. No production edit; patching lives in the harness. Task 1 must PROVE this mechanism runs one scenario end-to-end (bars processed > 0, indicator state populated).
2. **Snapshot rows + API contracts come via FastAPI `TestClient`, not a runner method.** The real `table-snapshot` logic lives in `strategy_routes.py:get_table_snapshot()` (route, ~line 918). Tasks 3 and 13 capture snapshot/contract shapes through `TestClient(app)` against a runner registered in the global registry — they do NOT reimplement the dict-builder. The `build_table_snapshot()` harness stub is removed; its docstring points to the TestClient approach.
3. **Accessors must be async-safe.** `closed_trades_for()` must not call `asyncio.run()` (breaks inside async tests). Provide an `async` accessor (`await load_trade_history(...)`) and, if a sync convenience is needed, guard against a running loop.

Task 1 acceptance is updated to: (a) the two smoke tests pass; (b) a new harness test proves `replay_to_end()` runs one golden scenario via the mocked data source (bars processed > 0); (c) `closed_trades_for` is async-safe; (d) no misleading stubs remain.

---

## Addendum B — Task 1.5: Offline Session Replay (post-Task-2 discovery, 2026-06-21)

Task 2 proved that `replay_to_end()` (which drives `_backfill_strikes()`) only seeds indicators — the entry/exit DECISION path (`can_enter_short/long` → `_execute_entry` / exit) lives in the candle loop `_process_bar` (strategy_runner.py ~1005–1151) and never runs under backfill. Result: P&L/decision/snapshot/rehydration goldens would be vacuous (all-zero), certifying nothing. **Task 1.5 adds a real offline session-replay; Tasks 2/3/7/9 then build on it. SPEC-1 may not begin until trade-lifecycle goldens are non-vacuous.**

### Task 1.5 — `ScenarioRunner.replay_session()` (harness-only, no production edits)
- **Goal:** drive the real candle-loop decision path over a golden scenario so entries/exits actually fire.
- **Mechanism:** for each on-grid 3-min bar in sequence: (a) set a mocked clock so the runner's "now" returns that bar's IST timestamp (scenario dates are 2026-05-11, so mocking the clock to bar timestamps makes `now.date()` and `is_in_session` consistent — no date-shift needed); (b) ensure the mocked data source returns candles up to that bar; (c) mock the tick/quote source so execution never hits the network; (d) invoke the candle-loop per-bar processing (`_process_bar` or the minimal sequence it requires) so `can_enter_*`/`_execute_entry`/exit logic runs. All patching lives in the harness.
- **Proof (acceptance):** a test asserting that for at least one scenario ≥1 trade is created (entry fires) — non-empty active or closed trades, OR an observed entry event. This is the non-vacuous proof. Keep `replay_to_end()` (indicator-seeding path) intact for indicator characterization.
- **If infeasible offline without a production seam:** report BLOCKED with the exact obstacle and the minimal harness-only seam needed — do NOT edit production code.

Task 2 (P&L) is then redone on `replay_session()`; its earlier all-zero goldens were discarded.
