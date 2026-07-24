# A4 — Project A Certification Report (evidence)

Phase A4 is evidence, not implementation. All results below were **executed** in a
backend environment (deps installed: fastapi, httpx, aiosqlite, pandas, numpy,
fyers-apiv3, kiteconnect, pytest). Where a result could not be executed it is marked
NOT RUN. Directive honored: any deviation is treated as an A3 regression, not new A4
behavior — none was found.

Baseline correction: `FINAL_PARITY_REPORT.md` is dated **2026-05-17**, ~2 months and
many LIVE-* commits before A3 (#118). Its hashes (`00a28ed3…`) are a stale artifact and
are NOT the correct A3 baseline. The correct parity check for A3 is **post-A3 vs its
parent commit `bb4d0b5` (pre-A3)** on the identical harness. This was performed by
swapping only `entry_coordinator.py` + `bar_processor.py` between the two revisions and
re-running; the working tree was restored to the merged A3 state afterward (verified by
empty `git diff`).

## 1. Replay SHA parity — all 4 golden scenarios (executed)

Harness: fresh SQLite DB per scenario, `StrategyRunner._process_bar` over all 375 bars,
per-bar execution hash. START = bar 0 hash, END = bar 374 hash. Identical config both
revisions. **These scenarios also exercised the adapter-rejection rollback path**
(`ENTRY_REJECTED_BY_ADAPTER | LIVE_NOT_READY`), i.e. the exact code A3 refactored.

| Scenario | START (post-A3) | END (post-A3) | START (pre-A3) | END (pre-A3) | Verdict |
|---|---|---|---|---|---|
| sideways_day | `a1cbf230083838f9…` | `7f11bf632964e89d…` | `a1cbf230…` | `7f11bf63…` | ✅ byte-identical |
| gap_up_day | `1a5c23e70827` | `263b960a5100` | `1a5c23e70827` | `263b960a5100` | ✅ byte-identical |
| high_vol_day | `0a72432a82ea` | `2107e1d8821a` | `0a72432a82ea` | `2107e1d8821a` | ✅ byte-identical |
| trending_day | `204f65c426a9` | `f4542b6a3a3d` | `204f65c426a9` | `f4542b6a3a3d` | ✅ byte-identical |

**Result: A3 is byte-identical to pre-A3 across every golden scenario, including the
rejection-rollback path.** The extracted `_rollback_entry_strike` helper is proven
verbatim; the happy-path try/except wrapper is proven inert.

## 2. Restart parity (executed)

`python -m parity.test_restart_parity` → **✅ RESTART PARITY PASSED — all fields survived
JSON round-trip exactly** (375-bar continuous vs restart-at-bar-200 RecursiveState
compare). A3 does not touch the indicator engine, as expected — confirmed no drift.

## 3. Metadata-exception rollback verification (executed)

`tests/test_execute_entry_exception_safety.py` → **2 passed.**
- An exception in the owned region (entry-metadata calc) rolls the strike back to flat
  (`lSig=0`, `ep=None`, `cnt_short=0`) and re-raises the original exception.
- The reused rollback helper resets both SHORT and LONG correctly.

## 4. Adapter-boundary verification (executed + inspection)

- Executed: the exception-safety test asserts `execution_service.execute_entry` is
  **never reached** when the owned region raises (ownership never transfers).
- Inspection: ownership transfers at `entry_coordinator.py:195`
  (`await execution_service.execute_entry(...)`); persistence commits inside the adapter
  at `trade_state.py:126` (`save_trade`, preceded by `active_trades.append` at `:119`);
  observable as `adapter_result.accepted is True` at `:208`. The rollback try wraps ONLY
  the owned region (metadata calc); the adapter call is deliberately OUTSIDE it, so once
  persistence commits rollback can never run.

## 5. Single-side byte-identical (executed)

Established by §1 — the golden scenarios ARE the existing single-config replays, and
post-A3 ≡ pre-A3 on all of them. No single-side behavior changed.

## 6. Project A regression suite (executed)

`pytest tests/test_execute_entry_exception_safety.py test_independent_decision_evaluation.py
test_independent_sides_validation.py` → **8 passed** (A1 config validation, A2 decision
independence, A3 exception-safety).

## 7. New same-bar LONG/SHORT scenario — NOT RUN (remaining A4 item)

A dedicated golden scenario that deterministically triggers a SHORT entry on one strike
and a LONG entry on a disjoint strike on the SAME bar, then certifies its hash as a new
golden. This requires authoring candle data engineered to cross both the sell-signal and
buy-signal thresholds simultaneously on different strikes — new golden authoring, best
done with the operator's data. NOTE: concurrent same-bar both-side dispatch is ALREADY
the existing behavior (short block then long block per strike across STRIKE_ORDER),
proven byte-identical in §1; A3 added isolation, not concurrency, and the isolation is
unit-proven in §3–4. This item adds breadth (an explicit dual-entry golden), not a new
safety guarantee. Recommended as a small dedicated follow-up.

## Verdict

A3 is certified byte-identical to pre-A3 on all executed evidence (4 golden scenarios
incl. rejection path, restart parity, full regression suite) and exception-safe
(metadata-rollback + adapter-boundary). No deviation found → no A3 regression. The only
outstanding A4 item is the NEW dual-entry golden scenario (§7), which is additive
breadth, not a gate on the proven safety invariants.
