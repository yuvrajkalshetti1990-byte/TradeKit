# Shared Project Context — tradingUi-main 2

Read this file before doing anything else.

## Architecture (single path — no exceptions)
Fyers API
→ CE/PE candles
→ data_engine.py (synthetic candle builder)
→ incremental_engine.py (recursive state)
→ signal_engine.py
→ strategy_runner.py
→ /v1/strategy/table-snapshot
→ StrikePricesTable.tsx (render only — no computation)

## Source of Truth
TradingView Pine Script (Yuvi-N-Short/Long MasterV6-Final).
Full Pine Script is committed in repository.
If Python differs from Pine: Python is wrong.
No reinterpretation. No intent-guessing. Match exactly.

## Runtime Configuration Source
Settings UI → strategy_config_nifty.json → engine config
All configurable values (scope, lots, thresholds, time exits,
flags) must be read from config. Never hardcode Pine defaults.

## Active State (as of 2026-05-16)
- Timeframe: 3-min candles (fixed from 5-min — confirmed)
- Engine: Ready for Monday 2026-05-19
- Market: Closed weekends. Engine must not run on weekends.
- All P1 infrastructure fixes complete.

## Confirmed Correct (verified against Pine source)
- DIV-001: Synthetic candle H/L — max(open,close)/min(open,close)
- DIV-002: VWMA rolling 35-bar buffer in RecursiveState
- DIV-003: VWAP session reset on day boundary
- DIV-004: /v1/strategy/table-snapshot single source of truth
- DIV-005: data_ready uses is not None not > 0
- DIV-006: Buy Str branch when ce_gain == pe_gain
- DIV-012: bars_since_cross tracked and persisted to DB
- DIV-013: Same-bar suppression in live _process_bar()
- T.MODE thresholds: EXACT MATCH to Pine getMode()
- IND.REG thresholds: EXACT MATCH to Pine getIndReg()
- Sell logic: EXACT MATCH (useOldLogic=True path)
- Session window: EXACT MATCH (09:15-14:30 IST)
- Scope restrictions: config-driven, S3 short / S2+S4 long
- EMA formula: EXACT MATCH (period 20, alpha 2/21)
- RSI formula: EXACT MATCH (RMA seeding correct)
- ROC formula: EXACT MATCH (period 14)
- DMI formula: EXACT MATCH to Pine custom calc_dmi
- CHOP formula: EXACT MATCH
- VWAP: ACCEPTABLE delta (0.64 vs Pine 334.37)
- Market hours guard: weekday + 09:00-15:35 IST
- strike_state composite PK: (strike_price, date)
- ROC/CHOP buffers preserved on crash recovery
- REPLAY_DATA_MISSING guard in backfill
- Fyers 429 stagger + retry (serial, 0.3s, max 3 retries)
- LTP display locked after market close
- Save candle exception logging fixed
- Bad Saturday trade (NIFTY_SHORT_2c65471e) cancelled

## Known Unresolved Divergences
- ROC delta: Pine -3.24 vs Python -5.33 (candle sequence issue
  from 175-bar corrupt dataset — expect resolution on Monday
  after clean 3-min session)
- RSI delta: Pine 41.87 vs Python 43.1 (same cause)
- DMI delta: +DI off +7.87, -DI off +14.82 (same cause)
- CHOP delta: Pine 37.74 vs Python 30.4 (same cause)
- These all expected to narrow significantly on Monday with
  clean 3-min candles. Root cause: mixed 5-min+3-min dataset
  from two engine runs on May 15 (now deleted from DB).

## Known Intentional Divergences (not bugs)
- DIV-014: S2 ceDO Pine bug — Pine passes ceDO1 (S1 CE day open)
  for S2's row. Python uses S2's own ce_day_open (correct).
  Decision: Keep Python correct. Documented 2026-05-16.
- Supertrend ATR source: Pine uses NIFTY spot ATR, Python uses
  straddle ATR. Supertrend is display-only, not in signal path.
  No trading impact. Frozen until P2 complete.
- calcMode=Auto: Pine resolves dynamically from volume>0 per bar.
  Python resolves statically to True for Auto mode. For NIFTY
  during market hours volume is never 0. No output difference.

## Pending Fixes (do before Monday)
- FIX: Long ignore_logic flag not implemented in entry_engine.py
  Config stores it, UI shows it, engine ignores it.
  When True: long entry fires on time gate only, no signal check.
- FIX: strategy_config_nifty.json shortStartTime "09.15" → "09:15"

## Pending Verification (Monday session)
- Candle count: expect 125 bars per strike for 2026-05-19
- Indicator values vs Pine after clean 3-min session
- FORENSIC_DATE_FORMAT → formats_match=True at 09:15
- All 5 rows populated, no blank rows, FRESH < 30s
- SIGNAL_SOURCE=BACKFILL during warmup
- SIGNAL_SOURCE=LIVE after warmup

## Frozen Until Monday Verified
- CHOP threshold hardcoded in regime_engine.py:100 and
  strategy_runner.py:1654 (should read from config but
  currently 61.8 in both places — no Monday impact)
- Supertrend formula gaps (display only, no signal impact)
- DIV-009: SuperTrend band ratchet direction
- DIV-010: day_open anchor multi-day
- DIV-011: candle-close buffer timing (15s vs 3s)
- atmDirState machine (not in signal path)
- Replay certification (Phase 3)
- Parity diff engine (Phase 3)

## Monday Morning Sequence
08:50 IST — Start backend, confirm no startup errors
09:05 IST — Start engine, watch backfill logs
09:15 IST — Confirm FORENSIC_DATE_FORMAT, all 5 rows live
09:45 IST — Query candle count (expect 10 bars per strike)
15:30 IST — Query final candle count (expect 125 bars)
After close — Export TradingView 3-min S3 CSV, run parity diff

## Files That Must Not Be Recreated
- pythonbackend/app/models/indicator_model.py — DELETED
- Any fallback endpoint for /market/strikes — REMOVED
- Any dual indicator computation path — FORBIDDEN

## Hard Rules — Never Violate
1. Frontend never computes indicators
2. No fallback pipelines
3. No dual indicator paths
4. No temporary logic
5. One fix at a time
6. No formula changes without Pine proof with line numbers
7. No architectural changes without root-cause proof
8. Never touch unrelated files
9. Every fix must state: root cause, evidence, exact files,
   exact lines, blast radius, rollback risk
10. Engine never runs outside market hours (Mon-Fri 09:00-15:35)
11. Settings UI values always override Pine Script defaults
12. Pine Script is authority for logic. Settings UI is authority
    for parameters.

## Handoff Artifacts
- PLAN.md — Planner output, consumed by Generator
- DIFF.md — Generator output, consumed by Reviewer
- REVIEW.md — Reviewer output, consumed by human

## Escalation
- Reviewer rejects once → Generator fixes and resubmits
- Reviewer rejects twice → escalate to human
- Human reviews REVIEW.md before any further changes

---

## Mission: Trading Engine Hardening (started 2026-06-10)

Branch: `claude/trading-engine-hardening-706c1i` | PRD: `HARDENING_PRD.md` (repo root)

### Phase status
- Phase 0 (PRD + repo audit): COMPLETE — awaiting Yuvi sign-off
- Phase 1 (parity registry/classifier): NOT STARTED — gated
- Phase 2 (capture/replay): NOT STARTED — gated
- Phase 3 (prod-readiness audit): NOT STARTED — gated

### Decisions made (Phase 0)
- Reuse-first: existing parity/ tools are kept as-is; Phase 1 adds
  divergence_registry.yaml + BUG/WHITELISTED/UNCLASSIFIED classifier
  + entry/exit signal diff + JSON report as additive layers.
- Existing app/replay/ is a diagnostic lab, NOT capture-substitute
  replay; Phase 2 adds raw JSONL capture at fyers_model boundary and
  REPLAY_DATE adapter substitution (interfaces.py seam already exists).
- Where this file conflicts with CLAUDE.md (Session 19), CLAUDE.md wins.

### STALE entries in this file (do not trust; corrections pending Q7)
- DIV-001 "Confirmed Correct" body-only H/L: superseded by Session 15
  4-candidate Pine formula (data_engine.py:265-266). ohlc_audit.py
  docstring "KNOWN BUG" is likewise stale.
- "indicator_model.py — DELETED": file exists and is imported by
  app/strategy/indicators.py:14 (CLAUDE.md lists it as a key file).
- "Long ignore_logic not implemented": forced-entry ignore_logic path
  implemented per CLAUDE.md Session 12 (tick-authority, 7s window
  Session 19).
- "Replay certification / Parity diff engine (Phase 3)" frozen list:
  parity tools now exist and are certified per FINAL_PARITY_REPORT.md.

### Open threads (blocking, owner: Yuvi)
- Q1–Q8 in HARDENING_PRD.md §9 — especially: whitelist confirmation
  for 11 divergence candidates, WS tick capture scope, injectable-clock
  approval for strategy_runner.py.
- TradingView full-day export CSV needed for Phase 1 success criteria.