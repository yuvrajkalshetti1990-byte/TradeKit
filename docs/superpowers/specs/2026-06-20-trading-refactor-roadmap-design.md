# Trading Platform Refactor Roadmap — Design Spec

- **Date:** 2026-06-20
- **Author:** Audit follow-up (brainstorming → design)
- **Status:** Approved-with-conditions (pending written-spec review)
- **Classification:** Class C (strategy / P&L / frozen files) — approval gate required before any code
- **Base rule:** This is a planning artifact. **No production code is written by this spec.** Frozen stages change *structure only*, never runtime behavior. **All artifacts are local-only; nothing is committed without explicit instruction.**

---

## 0. Context & Source

Derived from the 2026-06-20 production audit (62/100, Risky): a 5,618-LOC god-object (`strategy_runner.py`), duplicated P&L/seeding logic across ≥4 sites, no DB connection pooling against ~15 frontend pollers, frontend god-components. Live-trading *logic* is parity-locked and correct; the debt is structural.

**Governing constraint (CLAUDE.md §16):** `strategy_runner.py`, `entry_engine.py`, `indicator_model.py`, `incremental_engine.py`, `regime_engine.py`, `trade_state.py` are FROZEN / parity-certified. No frozen-file change ships without the full certification gate (§7).

## 1. Approved Conditions (must all be satisfied)

1. **Performance baseline collection** before any change (SPEC-0A).
2. **Expanded characterization harness** — state + day-open + reconciliation (SPEC-0).
3. **StrategyRunner ownership map** produced and reviewed **before SPEC-1** begins.
4. **Mandatory replay certification after every frozen stage.**
5. **Explicit rollback plan per stage.**
6. **No runtime behavior changes during frozen stages.**
7. **DB connection pool deferred** until all frozen work is certified.
8. **SPEC-0A Certification Infrastructure complete before SPEC-1 begins.**
9. **Signal / entry / exit decision characterization** — pin the actual trade decisions, not just their P&L (SPEC-0).
10. **Indicator output characterization** — pin RSI/ROC/EMA/VWMA/VWAP/ADX/±DI/CHOP/SuperTrend/Regime per bar (SPEC-0).
11. **Ownership map moved before SPEC-1** (was SPEC-2 prereq) — understand the runner before any frozen edit.
12. **One real-runtime baseline capture** in addition to the replay baseline (SPEC-0A).
13. **Certification executed twice** (determinism re-run) at every frozen stage.
14. **Explicit performance metrics** — absolute p50/p95/p99 numbers recorded, not only a relative "≤5%" rule (SPEC-0A).
15. **Dedicated stale-day-open regression tests** — pin the known broker-snapshot / day-open-freshness failure mode so a refactor cannot silently reintroduce it (SPEC-0).

Each condition is traced to its home in §10.

## 2. Decomposition

```
SPEC-0   Characterization Harness                          [no prod change]   ← behavioral truth
   └─► SPEC-0A  Certification Infrastructure                [no prod change]   ← measurement truth + stop conditions
          └─► SPEC-0B  StrategyRunner Ownership Map         [no prod change]   ← structural truth (Condition 3/11)
                 └─► SPEC-1  P&L / Snapshot consolidation   [FROZEN · parity-gated]
                        └─► SPEC-2  strategy_runner split    [FROZEN · parity-gated]
SPEC-3  Service layer / thin routers (A2)                   [non-frozen · parallel-allowed]
SPEC-4  DB connection pool (A3)                             [GATED behind full frozen-track cert]
SPEC-5  Frontend poller consolidation + god-components      [view-only]
SPEC-6  NIFTY index-prop wiring (B3) + scratch/ hygiene     [small · anytime]
```

Sequencing rules:
- Frozen track is strictly serial: **SPEC-0 → SPEC-0A → SPEC-0B → SPEC-1 → SPEC-2**, cert between each.
- **SPEC-1 does not begin until SPEC-0A AND SPEC-0B are complete** (Conditions 3, 8, 11). The ownership map is now a *pre-SPEC-1* deliverable: no frozen file is edited before its responsibilities are mapped.
- **SPEC-4 (DB pool) is deferred** until SPEC-1 **and** SPEC-2 are fully certified (Condition 7).
- SPEC-3, SPEC-5, SPEC-6 touch no frozen files and may proceed in parallel, each with its own tests + rollback.

Each spec gets its own detailed implementation plan and its own Class-C approval gate before code.

---

## 3. SPEC-0 — Characterization Harness (no prod change)

**Goal:** Pin current *observable behavior* — values, decisions, indicators, and known failure modes — so every later stage is provably behavior-preserving.

### 3.1 Coverage
- **P&L / banked** — 4 seeding sites: `strategy_runner.py:3958` (rehydration), `:4121`, `:4422-4424` (live exit).
- **Snapshot rows** — `:4799`, `:4982`, `:5101` builders.
- **strike_state** — per-strike serialization across a session.
- **Day-open** — acquisition + reliability (provisional 09:15 anchor + 09:18 confirm/correct).
- **Reconciliation** — candle reconciliation outputs (`app/replay/candle_reconciliation.py`).
- **Rehydration** — CLEAN_START vs CRASH_RECOVERY (the audit notes these diverge).
- **Signal / entry / exit decisions (Condition 9)** — per bar, capture: signal fired (`lSig`/`lSigLong`), entry decision + reason (incl. forced-entry ignore_logic), exit decision + reason (SL/TGT/trail/time/smart), and the resulting trade lifecycle events. Pins *what the engine decided*, not only the money.
- **Indicator outputs (Condition 10)** — per bar, capture RSI, ROC, EMA, VWMA, VWAP, ADX, +DI, −DI, CHOP, SuperTrend (+dir), Regime, T.MODE, T.TYPE, LEAD. Complements `parity_diff`/`tv_parity_diff` with a scenario-bound golden.
- **Stale-day-open regression (Condition 15)** — dedicated tests for the broker-snapshot corruption / day-open-freshness failure mode (the `vol_traded_today > 0` guard, `LIVE_TICK_0915_PROVISIONAL` → confirm path, and a stale prior-session LTP injection). Asserts the engine rejects stale day-open exactly as today.
- Invariant assertions (e.g. `banked == Σ realized/(lots·lot_size)`) as a complement.

> Baselines/snapshots (perf, memory, query, contract, state) are owned by **SPEC-0A**, not here.

### 3.2 Definition of Done
All characterization + decision + indicator + stale-day-open tests pass on the **unmodified** tree; CI wired to run `tests/characterization/`. **No production file modified. Local-only.**

### 3.3 Rollback (Condition 5)
Pure-additive (tests). Discard locally; zero runtime impact.

---

## 3A. SPEC-0A — Certification Infrastructure (no prod change) [Condition 8]

**Goal:** Establish *measurement* ground truth + explicit halt rules so a refactor that passes golden tests but drifts in a corner case (timing, query shape, state field, API field, memory) is still caught. All artifacts local-only under `docs/superpowers/baselines/2026-06-20/` and `tests/characterization/`.

### 3A.1 Replay coverage matrix
Matrix of runtime path × golden scenario marking covered / gap. Paths: live-tick, bootstrap/backfill, CLEAN_START, CRASH_RECOVERY, same-session exit, startup 09:15–09:35. Gaps closed (new fixtures) before SPEC-1, or explicitly accepted in writing.

### 3A.2 API contract snapshots
Response-shape snapshots for all 78 endpoints (field names, types, nullability). Diff = empty is Final-Gate criterion 9.

### 3A.3 Runtime state snapshots
Serialized `StrikeState`/`trade_state`/`strike_state` at checkpoints (post-warmup, post-first-exit, post-restart) per scenario.

### 3A.4 Query baseline
Inventory + snapshot of every SQL statement during a full replay (text, count, read/write). Yardstick for Final-Gate criterion 8.

### 3A.5 Performance baseline — explicit metrics (Conditions 1, 14)
Record **absolute numbers**, not only a relative rule:
- Per hot endpoint (`/table-snapshot`, `/status`, `/manual-trades`, `/mtm/summary`): p50, p95, p99 latency (ms) and req/sec, under ~15-poller load (1 and 3 tabs).
- Per-call DB open/close time (ms) + count over 60s steady polling.
- Candle-loop and tick-loop cycle time (ms).
- A committed table of these absolute values is the reference; the ≤5% rule (Final-Gate 6) is applied **on top of** the recorded numbers.

### 3A.5b Real-runtime baseline (Condition 12)
In addition to the replay-driven baseline, capture **one baseline against a genuinely running backend** (live process serving the hot endpoints under the real poller load), recording the same metrics. Replay baselines can hide event-loop/IO effects; the real-runtime capture grounds the numbers in production-shaped conditions.

### 3A.6 Memory baseline
Process RSS + peak over steady polling + full-session replay. Yardstick for Final-Gate criterion 7 (≤10%); absolute MB recorded.

### 3A.7 Stop conditions
Explicit halt-and-rollback rules, each with a concrete threshold once baselines exist:
- Any replay/parity FAIL (golden, restart, tv_parity).
- Any characterization assertion change (value, decision, indicator, or state snapshot).
- API contract diff non-empty.
- Query baseline net-new write or count increase beyond the set threshold.
- Performance regression > 5% **or** any absolute p95 exceeding the recorded number by the set margin.
- Memory regression > 10%.
- Any unexplained delta with no identified benign cause.
On trip: revert the stage's local changes, log the trip, do not proceed.

### 3A.8 Definition of Done
All matrices/snapshots/baselines (replay **and** real-runtime) captured + reviewed; coverage gaps closed/accepted; stop conditions documented + wired into the per-stage checklist. **No production file modified. Local-only.**

### 3A.9 Rollback (Condition 5)
Pure-additive (docs + snapshot fixtures). Discard locally.

---

## 3B. SPEC-0B — StrategyRunner Ownership Map (no prod change) [Conditions 3, 11]

**Goal:** Map the 5,618-LOC runner before any frozen edit. Delivered as `docs/superpowers/2026-06-20-strategy-runner-ownership-map.md`. Classifies all 72 methods by: (a) candle vs tick authority; (b) state mutated (`lSig`, `lSigLong`, `banked`, `pnlPoints`, `tick_high/low`, `active_trades`, `forced_entry_used`, …); (c) read-only vs mutating; (d) call graph; (e) which SPEC-0 characterization test currently covers it. **Must be complete and reviewed before SPEC-1.** No code.

---

## 4. SPEC-1 — P&L / Snapshot consolidation (FROZEN · parity-gated) [after SPEC-0A + SPEC-0B]

**Goal:** Collapse duplicated P&L/banked + snapshot-row logic into single sources. **Same math, one copy. No behavior change (Condition 6).**

- New `app/strategy/pnl/banked.py` — pure `seed_banked()`, `realize_points()`.
- New `app/strategy/snapshot/builder.py` — pure `build_trade_row()`.
- Re-point all call sites (`:3958/4121/4422-4424`, `:4799/4982/5101`) to delegate.

### 4.1 Definition of Done (Conditions 4, 13)
1. All SPEC-0 characterization (incl. decision + indicator + stale-day-open) + SPEC-0A snapshots: green, unchanged.
2. Replay cert: 4 golden scenarios SHA-256 identical to `FINAL_PARITY_REPORT.md`.
3. `python -m parity.test_restart_parity` passes (375 bars).
4. `python -m parity.tv_parity_diff --tv <export>` zero FAILs.
5. Performance + memory within SPEC-0A baselines (absolute + ≤5%/≤10%).
6. **Full certification executed twice** (back-to-back, identical results) — Condition 13.
7. No stop condition tripped (§3A.7).

### 4.2 Rollback (Condition 5)
Single local change set; old call sites restored on revert; new modules unreferenced after revert. Characterization + SPEC-0A snapshots confirm pre/post identity.

---

## 5. SPEC-2 — strategy_runner split (FROZEN · parity-gated)

**Goal:** Split the god-object into `loops/candle_loop.py`, `loops/tick_loop.py`, `pnl/`, `snapshot/`, `rehydration.py` behind **identical method signatures**. Structure only (Condition 6). Ownership map (SPEC-0B) is the blueprint — already produced before SPEC-1.

### 5.1 Definition of Done
Same 7-point cert as §4.1 (incl. twice-run, Condition 13), re-run in full after the split.

### 5.2 Rollback (Condition 5)
One change set per extracted module; signatures unchanged so revert is mechanical. Characterization + parity + SPEC-0A snapshots confirm identity at each step.

---

## 6. SPEC-3 / 4 / 5 / 6 (summary; each gets its own detailed spec later)

- **SPEC-3 Service layer (non-frozen):** logic out of fat routers into `app/services/`; routers thin. Tests: existing API tests + new service unit tests + SPEC-0A contract snapshots unchanged.
- **SPEC-4 DB pool (DEFERRED — Condition 7):** shared/long-lived connection. **Starts only after SPEC-1 + SPEC-2 fully certified.** Gated against SPEC-0A perf/query baseline (incl. real-runtime).
- **SPEC-5 Frontend (view-only):** one `PollingProvider`/`useEngineSnapshot` hook replacing ~15 intervals + hidden-tab/error backoff; split `StrategySettingsModal.tsx` (2,254) and `page.tsx` (1,345).
- **SPEC-6 NIFTY + hygiene:** wire `index` prop through `AccountSummary.tsx` fetches (`:357/431/654`); move `scratch/`,`audit_*.py` out of the runtime import tree.

---

## 7. Certification Gate (shared definition for frozen stages)

Every frozen stage (SPEC-1, SPEC-2) is "done" only when ALL pass — and the whole gate is **executed twice back-to-back with identical results (Condition 13)**:
1. Characterization golden (values + decisions + indicators + stale-day-open) + SPEC-0A snapshots — unchanged.
2. Replay cert — 4 golden scenarios SHA-256 match.
3. Restart parity — 375 bars.
4. TV parity diff — zero FAILs.
5. Performance + memory — within SPEC-0A absolute baselines and ≤5%/≤10%.
6. No stop condition tripped (§3A.7).
7. Class-C approval gate — explicit human approval before merge.

## 8. Risks & Mitigations

| Risk | Mitigation |
|------|------------|
| Refactor silently changes P&L | SPEC-0 golden + invariants; parity cert |
| "Parity-certified" but corner-case behavior drift | SPEC-0A state/contract/query snapshots + stop conditions; cert run twice (Condition 13) |
| Decision/indicator drift hidden behind equal P&L | Decision + indicator characterization (Conditions 9, 10) |
| Stale day-open reintroduced | Dedicated stale-day-open regression (Condition 15) |
| Replay hides real IO/event-loop effects | Real-runtime baseline (Condition 12) |
| Ownership misunderstood before editing runner | Ownership map before SPEC-1 (Conditions 3, 11) |
| DB pool destabilizes frozen core mid-flight | Pool deferred until frozen cert complete (Condition 7) |
| Hard-to-revert change | One revertable change set per stage; explicit rollback (Condition 5) |

## 9. Out of Scope

No new features, no indicator/Pine changes, no LIVE-execution changes, no schema changes, no broker-adapter changes. Pure code-quality / scalability / maintainability.

## 10. Condition Traceability

| Condition | Home |
|-----------|------|
| 1 Perf baseline | §3A.5 |
| 2 Expanded harness | §3.1 |
| 3 Ownership map before SPEC-1 | §2, §3B |
| 4 Replay cert after every frozen stage | §4.1, §5.1, §7 |
| 5 Rollback per stage | §3.3, §3A.9, §4.2, §5.2, §6 |
| 6 No runtime behavior change in frozen stages | §4, §5, §9 |
| 7 DB pool deferred | §2, §6 (SPEC-4) |
| 8 SPEC-0A before SPEC-1 | §2, §3A |
| 9 Signal/entry/exit characterization | §3.1 |
| 10 Indicator output characterization | §3.1 |
| 11 Ownership map moved before SPEC-1 | §2, §3B |
| 12 Real-runtime baseline | §3A.5b |
| 13 Certification executed twice | §4.1, §5.1, §7 |
| 14 Explicit performance metrics | §3A.5 |
| 15 Stale-day-open regression | §3.1 |

---

## 11. Final Readiness Gate (refactor-complete bar)

Not complete until ALL pass (applied per frozen stage and at roadmap close):

| # | Criterion | How verified |
|---|-----------|--------------|
| 1 | All golden tests pass | `tests/characterization/` green (values + decisions + indicators + stale-day-open) |
| 2 | All replay tests pass | 4 golden scenarios SHA-256 match |
| 3 | Crash recovery pass | CRASH_RECOVERY rehydration test green |
| 4 | Reconciliation pass | reconciliation test green |
| 5 | Day-open replay pass | day-open acquisition + reliability + stale-day-open green |
| 6 | No performance regression > 5% | vs SPEC-0A absolute baseline (replay + real-runtime) |
| 7 | No memory regression > 10% | RSS/peak vs SPEC-0A baseline |
| 8 | No new DB writes | SPEC-0A query baseline diff = 0 net-new writes; schema unchanged |
| 9 | No API contract changes | SPEC-0A 78-endpoint contract snapshot diff = empty |
| 10 | Certification reproducible | full gate run twice, identical results (Condition 13) |

Notes:
- Criteria 6/7/8/9 measured against **SPEC-0A** baselines (§3A), incl. the real-runtime capture (§3A.5b).
- Criterion 10 makes determinism of the gate itself an explicit exit bar.

### Traceability addendum
| Final-gate item | Home |
|-----------------|------|
| 1 Golden | §3.1, §11 |
| 2 Replay | §4.1, §7, §11 |
| 3 Crash recovery | §3.1, §11 |
| 4 Reconciliation | §3.1, §11 |
| 5 Day-open (+stale) | §3.1, §11 |
| 6 Perf ≤5% | §3A.5, §3A.5b, §11 |
| 7 Mem ≤10% | §3A.6, §11 |
| 8 No new DB writes | §3A.4, §11 |
| 9 No API contract change | §3A.2, §11 |
| 10 Cert twice | §7, §11 |
