# Replay Coverage Matrix (SPEC-0A.1)

Runtime path × golden scenario. Cell = covering characterization test, or GAP.
Scenarios: gap_up_day (GU), high_vol_day (HV — fires trades), sideways_day (SW), trending_day (TR).

| Runtime path | GU | HV | SW | TR | Covering test |
|--------------|----|----|----|----|---------------|
| bootstrap/backfill (indicators) | ✓ | ✓ | ✓ | ✓ | test_replay / test_indicators (10) |
| candle-loop decision (entry/exit) | ✓¹ | ✓ | ✓¹ | ✓¹ | test_session_replay, test_decisions (9) |
| P&L / banked accrual | ✓¹ | ✓ | ✓¹ | ✓¹ | test_pnl_banked (2), test_invariants (8) |
| strike_state serialization | ✓ | ✓ | ✓ | ✓ | test_strike_state (4) |
| day-open anchor | ✓ | ✓ | ✓ | ✓ | test_day_open (5) |
| rehydration CLEAN_START | ✓² | ✓² | ✓² | ✓² | test_rehydration (7) |
| rehydration CRASH_RECOVERY | ✓² | ✓² | ✓² | ✓² | test_rehydration (7) |
| live-tick path (_tick_loop/_tick_update) | GAP | GAP | GAP | GAP | **not driven offline** |
| stale-day-open guard | GAP | GAP | GAP | GAP | Task 11 (pending) |
| candle reconciliation | GAP | GAP | GAP | GAP | Task 6 (pending — DB-heavy) |
| API/table-snapshot contract | GAP | GAP | GAP | GAP | Task 3/13 (pending — TestClient) |

¹ Decision path drives the BACKFILL twin (~2995), not live `_process_bar` (~1005-1151); shares execution/P&L primitives. GU/SW/TR fire 0 trades with default config (signal landscape characterized) — captured as current truth.
² Rehydration seeding filters `source=="LIVE"`; replay trades are BACKFILL → seeds 0. Golden pins the LIVE-only filter. Meaningful seeding-math characterization needs synthetic LIVE-trade injection (deferred).

## Accepted gaps (before SPEC-1)
SPEC-1 (P&L/snapshot consolidation) touches only the shared `_execute_entry/_execute_exit/banked` primitives + snapshot builder — covered by tests 2/8/9. The GAP rows (tick path, stale-day-open, reconciliation, live-decision-orchestration) are NOT touched by SPEC-1 and are accepted-with-note for now; they MUST be closed before SPEC-2 (the runner split touches all paths).
