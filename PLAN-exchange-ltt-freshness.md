# PLAN: Exchange-timestamp (LTT) freshness telemetry — close the "frozen upstream reads fresh" gap

**Rank: 5 of 5 — do LAST, and only after PLAN-ws-tick-delivery-p0 is closed** (this plan
consumes the same tick pipeline; instrumenting a broken pipe measures the wrong thing).

**Class: C** (LIVE readiness / market-data ownership). Route: Planner → **approval gate** →
Code → Test → Audit/Live. This plan deliberately ships **telemetry only** (stage 1); changing
any gate (stage 2) is a separate future approval.

---

## Goal

`PRODUCTION_READINESS_AUDIT.md` residual (line ~190): freshness today means "we received
*something* recently" — receive-time based. A frozen upstream that keeps serving the same
stale LTP during NORMAL_OPEN still reads fresh. The exchange's own `last_traded_time` (LTT)
is already flowing per symbol into `runner._ltt_cache` (epoch seconds, WS full-data mode —
written at `tick_processor.py:78` and `:98`) but is only used for the session-tick-validity
guards (`tick_processor.py:244-274`), not for ongoing freshness.

Stage 1 deliverable: expose per-leg LTT age as **evidence** in the readiness facts and the
market-data health endpoint, plus one structured log when receive-fresh and LTT-fresh
disagree. **No gate, no blocker, no execution behavior changes.**

## Files to touch

1. `pythonbackend/app/services/live_readiness.py` — inside
   `collect_runtime_readiness_facts`, forced-entry branch (lines ~70-90): alongside the
   existing `youngestTickAgeSeconds` evidence, add `youngestLttAgeSeconds` computed from
   `runner._ltt_cache` (evidence dict only — do NOT touch `facts["market_data_fresh"]`).
2. `pythonbackend/app/routes/market_data_health_routes.py` — add per-symbol
   `lttAgeSeconds` next to the existing recv-age fields (it already reads
   `runner._tick_received_at_cache` at line 138 and has `_first_tick(ltp, ltt_epoch)` at
   line 48 — follow that pattern).
3. `pythonbackend/app/strategy/tick_processor.py` — one rate-limited structured log
   `TICK_FRESHNESS_DIVERGENCE | sym=... | recv_age=... | ltt_age=... | ltp=...` when
   recv_age ≤ 60s but ltt_age > 300s during market hours (at most once per symbol per
   5 minutes). Place it in the health/staleness section (near the existing per-symbol recv
   lookups at lines ~745-790), NOT in the hot per-tick path.
4. `pythonbackend/tests/test_ltt_freshness_telemetry.py` — new tests.

**Do not touch:** `execution_service.py` gating, `entry_engine.py` (frozen),
`_readiness_ok`, any `facts["market_data_fresh"]` assignment, PAPER path, exit path.

## Step-by-step

1. Read the LIVE-22 rules first: CLAUDE.md §13.5 and Architecture Law #7. The collector
   (`live_readiness.py`) is the single fact authority — evidence goes there; nothing new goes
   into `execution_service`.
2. Implement the three read-only surfaces above. LTT math:
   `ltt_age = now_epoch - ltt` where `ltt = runner._ltt_cache.get(sym, 0)`; **treat `ltt == 0`
   as "unknown", never as "infinitely stale"** — emit `lttAgeSeconds: null` for it.
3. Tests:
   - Collector: with a fake runner whose `_ltt_cache` has fresh/stale/zero entries, assert
     `evidence["youngestLttAgeSeconds"]` is correct and `facts["market_data_fresh"]` is
     **byte-identical** to before (parametrize forced-entry True/False).
   - Zero-LTT: assert `null`/absent, not a huge number.
   - Divergence log: recv fresh + ltt stale → one log; repeated within 5 min → no second log.
4. Full gate battery (engine-adjacent change — memory-verified recipe):
   - `.venv/bin/python -m pytest pythonbackend/tests/` — baseline 1219 passed, 0 failed.
   - `pythonbackend/tools/arch_audit.py --check` (BlastContext CLI is broken under system
     python — tree_sitter missing; use arch_audit).
   - Sandboxed replay cert: same-tree before/after hash identity via `scripts/certify_parity.py`
     in a scratch dir (patch `app.config.DATA_DIR` + `db.database.DB_PATH`, orchestrator file
     `{"selectedMode": "PAPER"}`, copy `data/golden_scenarios`, `init_db()`, run twice pre-change
     to prove harness determinism). Do NOT trust `FINAL_PARITY_REPORT.md` hashes — stale.
   - `python -m parity.test_restart_parity`.
5. Observe 3 live sessions (server logs + `/api/v1/market-data/health` samples). Deliverable:
   a short table per session — max ltt_age per leg during NORMAL_OPEN, count of
   `TICK_FRESHNESS_DIVERGENCE` lines, and whether any divergence coincided with real staleness.
6. **Stop.** Stage 2 (making LTT age a readiness fact that can block a forced entry) is a
   separate Class C task requiring operator approval with the stage-1 data in hand.

## Edge cases a weaker model would miss

- **Illiquid strikes legitimately have old LTT while the feed is perfectly healthy** — deep
  OTM legs may not trade for minutes. That is exactly why stage 1 is telemetry-only: a naive
  `ltt_age > 60 → stale` gate would block valid entries. Do not add any gate.
- `ltt == 0` means "no full-data WS message yet" (dict default at `tick_processor.py:78`
  `tick.get("ltt", 0)`), not epoch 1970. Guard it explicitly.
- LTT is exchange clock; local is server clock — allow for a few seconds of skew; never assert
  `ltt_age >= 0` in tests with real clocks (use injected `now`).
- The broker snapshot corruption case (Session 13: subscription snapshot stamps LTT=09:15
  while serving yesterday's LTP) means a *fresh-looking LTT can still be a lie* at the open —
  the existing `vol_traded_today > 0` guard covers entry validity; your telemetry must not
  duplicate or replace it.
- The divergence log must be rate-limited **per symbol** and must not allocate/format strings
  on the no-log path — the tick loop runs at 1 Hz across 10 symbols.
- `collect_runtime_readiness_facts` output for **normal** entries must remain byte-identical
  (LIVE-22 contract). Adding keys to `evidence` on the forced-entry branch is allowed; changing
  any existing key or any `facts[...]` value is not.
- Tests `test_live_forced_entry_readiness.py` (12 tests) and
  `test_market_open_entry_service.py` (12 tests) must not be modified, deleted, or skipped.
- Deploy only after 15:30 IST close (user trades LIVE from 09:15 daily).

## Acceptance criteria

- [ ] `/api/v1/market-data/health` shows `lttAgeSeconds` (number or null) per subscribed symbol.
- [ ] Forced-entry readiness evidence contains `youngestLttAgeSeconds`; `market_data_fresh`
      values unchanged for identical inputs (test-proven, both entry contexts).
- [ ] Divergence log fires in a synthetic test (recv fresh / ltt stale) and is rate-limited.
- [ ] Full gate battery green: pytest baseline, arch_audit --check, sandboxed replay cert
      hash-identity, restart parity.
- [ ] 3-session observation table delivered; stage-2 recommendation (gate / no gate, with
      thresholds) written up for operator decision.
