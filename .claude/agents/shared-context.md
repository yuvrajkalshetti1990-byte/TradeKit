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
TradingView Pine Script only.
If Python differs from Pine: Python is wrong.
No reinterpretation. No intent-guessing. Match exactly.

## Active Wave
Check git log for latest parity/wave-* or parity/fix-* commit.

## Resolved Divergences
- DIV-001: Synthetic candle H/L — max(open,close) / min(open,close) only
- DIV-002: VWMA rolling 35-bar buffer in RecursiveState
- DIV-003: VWAP session reset on day boundary in incremental_engine
- DIV-004: /v1/strategy/table-snapshot is single source of truth
- DIV-005: data_ready uses is not None not > 0
- DIV-006: Buy Str branch added when ce_gain == pe_gain
- DIV-012: bars_since_cross tracked and persisted to DB
- DIV-013: Same-bar suppression guard in live _process_bar()

## Known Unresolved Divergences
- ROC sign mismatch
- RSI / +DI / -DI consistently higher than Pine
- CHOP divergence
- Possible replay contamination
- Possible warmup off-by-one
- Possible candle sequence corruption
- Possible duplicate or missing bars

## Note on Synthetic Candle OPEN
Synthetic OPEN values already match Pine.
Arithmetic is mostly correct.
Focus investigation on historical sequence and recursive state.

## Hard Rules — Never Violate
1. Frontend never computes indicators
2. No fallback pipelines ever
3. No dual indicator paths
4. No temporary logic
5. One fix at a time
6. No formula changes without Pine proof with line numbers
7. No architectural changes without root-cause proof
8. Never touch unrelated files
9. Every fix must state: root cause, evidence, exact files, exact lines, blast radius, rollback risk

## Handoff Artifacts
- PLAN.md — produced by Planner, consumed by Generator
- DIFF.md — produced by Generator, consumed by Reviewer
- REVIEW.md — produced by Reviewer, consumed by human or orchestrator

## Escalation
- Reviewer rejects once → Generator fixes and resubmits
- Reviewer rejects twice → escalate to human, stop all agent work
- Human must review REVIEW.md before any further changes

## Files That Must Not Be Recreated
- pythonbackend/app/models/indicator_model.py — DELETED, must stay deleted
- Any fallback endpoint for /market/strikes — REMOVED, must stay removed
