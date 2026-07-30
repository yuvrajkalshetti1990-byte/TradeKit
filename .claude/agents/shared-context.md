# Shared Project Context - tradingUi-main 2

Read this file before using any repo-local agent.

This file is workflow context only. The authoritative project rules remain
`AGENTS.md`, `CLAUDE.md`, and `ARCHITECTURE.md`.

## Execution Mode

Current system mode is **PAPER / SIM with live market data**.

Never describe the current engine as true LIVE broker execution. True LIVE is
blocked unless the user explicitly approves it separately and requires broker
leg fills, partial-fill handling, order status reconciliation, and fill-based
P&L.

## AI Market Intelligence Engine (advisory subsystem)

A separate, advisory-only subsystem lives under `pythonbackend/app/ai_intel/`
(rules-decide/LLM-reviews architecture; baseline:
`docs/AI_MARKET_INTELLIGENCE_ENGINE_DESIGN.md`). It is NOT part of the trading
pipeline and must never be confused with it:

- It never places, cancels, or modifies an order, and never calls a broker
  adapter. It cannot mutate `strategy_state`, `trades`, or
  `strike_selection_master` — its only writes are to its own `ai_*` tables
  (`db/ai_models.py`).
- Boundary is mechanically enforced: `app/ai_intel/safety.py::assert_advisory_boundary()`
  (AST-scanned, deny-by-default allowlist) — a lint-level guarantee, not just
  a convention. `tests/test_ai_import_boundary.py` fails the build on a
  violation.
- Master kill switch (`ai_settings.json::masterEnabled`, default **OFF** on a
  fresh deploy) halts every AI job within one scheduler tick (~20s).
- Run times (IST, sibling scheduler in `app/ai_intel/scheduler.py` — never
  `auto_schedule.py`): 15:45 post-close (Stage E + Phase 0 pack), 17:30
  conditional refinement, 09:05 NSE-cookie prewarm, 09:08:15 Phase 1
  (pre-open, hard deadline 09:11:00), 09:15:00 ΔOI baseline capture,
  09:18:15/09:21:15 (configurable) Phase 2 baseline, debounced event-driven
  Phase-2 re-runs armed until 11:00, and 09:18–15:15 15-min zero-LLM-cost
  timeline re-scores.
- Every recommendation renders with an ADVISORY pill; the only action path is
  a human clicking "Use AI strikes," which posts through the EXISTING manual
  strike-selection endpoint — the AI code path itself never touches it.
- Settings UI: Trading Platform Settings → "🤖 AI" tab. API surface:
  `/api/v1/ai-intel/*` (settings, status, run/{phase}, today, predictions,
  timeline, scoreboard).

## Sequential Agent Workflow

Use task-size control before running agents. Do not run the full chain by
default.

Class A - tiny/safe:

- UI text, tooltip, CSS, or small display-only change.
- No strategy, MTM, DB, broker, execution, live market-data ownership, or frozen
  files.
- Flow: `02-code -> 03-test`.
- Max output: 10 bullets total.

Class B - medium:

- Small backend/UI change with limited ownership impact.
- No broker/LIVE/execution/DB mutation.
- Flow: Planner Lite inside `01-planner` -> `02-code -> 03-test`.
- Planner Lite max: 8 bullets.
- No final audit unless ownership risk is found.

Class C - risky:

- Strategy logic, signals, MTM, DB/schema, broker, execution, live market-data
  ownership, frozen files, or high-risk runtime ownership.
- Flow: `01-planner -> approval gate -> 02-code -> 03-test -> 04-audit-live`.

Live-market validation only:

- Flow: `04-audit-live` read-only.
- No code agent unless the audit finds a specific approved fix.

Slash commands:

- `/paper-lite <task>`: minimal Class A/B flow.
- `/paper-workflow <task>`: classified flow; full chain only for Class C.

No agent may skip ahead. Each agent must produce a short handoff for the next
agent. If scope becomes ambiguous, risky, or conflicts with architecture, stop
and report instead of guessing.

Legacy prompt files such as `planner.md`, `generator.md`, and `reviewer.md` are
older Pine-parity prompts. For the requested sequential workflow, prefer the
numbered agents and `.claude/commands/paper-workflow.md`.

## Ownership Method

Always trace:

`source -> transformation -> consumer`

For trading-data work, use the full ownership chain where relevant:

`Config -> Runtime state -> Subscription -> Fyers REST/WS source -> Cache -> Transform -> API -> UI -> Safety/P&L`

Separate runtime paths:

- live tick path
- candle close path
- bootstrap/backfill path
- crash recovery/rehydration path
- UI/API path

Never assume one path proves another.

## Primary Source Of Truth

Frontend is view-only. The main strategy table consumes backend snapshot data
only:

`GET /api/v1/strategy/table-snapshot`

Frontend must not calculate EMA, VWAP, VWMA, RSI, ROC, DMI, ADX, CHOP,
SuperTrend, synthetic prices, strategy state, or P&L ownership.

## PAPER / LIVE Safety

Allowed in live validation:

- read-only feed health checks
- websocket/subscription status checks
- option symbol checks
- tick freshness checks
- API/status endpoint checks
- UI/API consistency checks
- log inspection
- PAPER-mode behavior validation

Forbidden unless explicitly approved by the user:

- broker order placement
- broker square-off
- LIVE mode enablement
- execution-mode changes
- broker adapter safety-gate changes
- destructive DB mutation
- real fill simulation pretending to be LIVE

## Locked Non-Regression Rules

Do not regress these fixes:

1. Synthetic straddle OHLC must use Pine-correct construction:
   `open = CE open + PE open`,
   `close = CE close + PE close`,
   `high = max(open, close, CE high + PE low, CE low + PE high)`,
   `low = min(open, close, CE high + PE low, CE low + PE high)`.
2. `_is_on_grid` must reject weekends, pre-open bars, and post-close bars.
   Valid market session: Monday-Friday, 09:15-15:30 IST.
3. `bootstrap_from_series` must replay from an empty `IndicatorSnapshot`.
   Do not reintroduce `seed_recursive_state` plus partial replay.
4. Opening Trade Mode (openingTradeMode: BOTH | CE_ONLY | PE_ONLY, short/long sections) affects ONLY the ignore_logic opening entry's execution instrument (trade option_type + pricing via app/strategy/leg_pricing.py). Signals, indicators, exit decisions, and the Pine anchors (ep/epLong/hh) remain on the synthetic straddle. Consumption rides forced_entry_used. BOTH must stay byte-identical to pre-feature behavior.
5. EMA and VWMA lengths are config-owned across Settings UI, saved config,
   bootstrap, live warmup, incremental update, chart replay, and UI display.
6. Forced 09:15 entries must use first valid CE/PE session ticks, not a drifting
   latest cache. Valid tick requires `ltt >= session open`,
   `vol_traded_today > 0`, finite positive `ltp`.
7. Charts consume backend-owned candles and backend-owned indicator series.
   No frontend indicator recalculation, mock prices, random candles, or
   hardcoded indicators.
8. Execution labels must remain honest: current engine is PAPER with live data.
9. Removed Settings fields must not return unless real runtime/chart consumers
   exist: Start Date, End Date, Strategy Tag, Tag Color, Strategy Lag, Lag Mode.

## BlastContext Gate (mandatory before reading broad files)

Before any agent reads unrelated files or runs broad Grep/Glob:

**Step 1 — Refresh graph if source files changed:**
```bash
git status --porcelain \
  | grep -qE '\.(py|ts|tsx|js|jsx|json|md|yml|yaml)$' \
  && python3 -m blast_context.cli scan-project
```
- `scan-project` builds one unified graph for pythonbackend + trading-ui (1-2s).
- Skip if the working tree is clean.

**Step 2 — Run radius/context on the target file(s):**
```bash
python3 -m blast_context.cli radius <target_file>
python3 -m blast_context.cli context <target_file>
```

**Step 3 — Read only returned files first.**
- Broad Grep/Glob is allowed only when the graph returns nothing useful or the owner is unknown.
- Do not open unrelated files based on intuition. Use graph output as the reading list.

**After Code Agent changes files:**
```bash
python3 -m blast_context.cli radius <each_changed_file>
```
Pass this blast-radius output to Test Agent. Test Agent starts with affected files.

If `blast_context` fails (e.g. import error), fall back to manual blast analysis:
read target files, grep callers, enumerate signature/return changes, confirm
no frozen files are touched.

## Frozen / High-Risk Boundaries

Do not modify without explicit approval:

- `pythonbackend/app/strategy/entry_engine.py`
- `pythonbackend/db/models.py`
- `pythonbackend/db/database.py`
- trade persistence or schema files
- live execution / broker order logic
- strategy runner position rehydration block

High-risk files require blast-radius analysis before edits:

- `strategy_runner.py`
- `entry_engine.py`
- `indicator_model.py`
- `incremental_engine.py`
- `regime_engine.py`
- `trade_state.py`

## Validation Discipline

Trading logic changes require replay, restart, parity, warmup, and state
persistence verification.

UI-only changes require engine-down, no-fallback, and snapshot-only validation.

Live-market validation is only read-only. If the market is closed, label live
validation as pending and list exact next-session checks.

Never return PASS unless evidence proves it.

## Token Discipline

- Be token-efficient.
- Do not restate project history unless directly needed.
- Do not perform broad audits.
- Do not inspect unrelated files.
- Do not explain obvious safety rules repeatedly.
- Return concise evidence only.
- Prefer exact file/function evidence over long commentary.
- If the task is small, keep output under 10 bullets.
