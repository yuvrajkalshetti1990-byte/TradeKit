# Stop Conditions + Per-Stage Pre-Merge Checklist (SPEC-0A.7)

A frozen stage (SPEC-1, SPEC-2) HALTS and rolls back immediately if any condition trips.

## Stop conditions
| # | Trip | Threshold |
|---|------|-----------|
| 1 | Characterization golden change | ANY diff in tests/characterization/snapshots/* (pnl, strike_state, indicators, decisions, day_open, rehydration) |
| 2 | Replay/parity FAIL | any golden-scenario SHA mismatch; restart_parity FAIL; tv_parity_diff FAIL |
| 3 | Invariant break | test_invariants fails (banked != Σ realized/(lots·lot)) |
| 4 | API contract diff | Task-13 contract snapshot non-empty diff (when implemented) |
| 5 | New DB write | query baseline net-new write or stmt-count increase > 1.5× baseline (when implemented) |
| 6 | Perf regression | > 5% vs baseline OR any hot-endpoint p95 over recorded absolute (when baseline exists) |
| 7 | Memory regression | > 10% RSS/peak vs baseline (when baseline exists) |
| 8 | Unexplained delta | any behavioral change with no identified benign cause |

On trip: revert the stage's working-tree changes, log the trip in the ledger, do not proceed.

## Per-frozen-stage pre-merge checklist (copy into SPEC-1/SPEC-2 DoD)
- [ ] `python -m pytest tests/characterization/ -q` — all green, snapshots unchanged
- [ ] Replay cert: 4 golden scenarios SHA match `FINAL_PARITY_REPORT.md`
- [ ] `python -m parity.test_restart_parity` passes (375 bars)
- [ ] `python -m parity.tv_parity_diff --tv <export>` zero FAILs
- [ ] Perf + memory within SPEC-0A baselines
- [ ] **Full certification executed TWICE, identical results** (Condition 13)
- [ ] No stop condition tripped
- [ ] Class-C human approval obtained before merge

## Determinism note
All characterization tests verified to pass on a second consecutive run (capture is stable). The "cert twice" rule extends this to the full gate.
